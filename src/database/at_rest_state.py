"""
Which at-rest stores are encrypted, read from the files themselves (R742, row 146).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

"Encrypt my store" covers several files under ONE passphrase: the corpus first, then the custody log, then the versioned-source
lanes (``encrypt_tool.encrypt_all``). A later store can fail after the corpus is already ciphertext (a file another program holds,
a full disk). Before R742 that left the app running keyless against an encrypted corpus, the other stores in the clear, and no way
to finish: the encrypt route only accepts a plaintext store.

So this module answers three questions, always from the files' own headers, never from what a run meant to do:

* :func:`status`: which stores exist, which are encrypted, which are still plaintext beside an encrypted corpus (``pending``), and
  whether the whole set is encrypted (``complete``). ``complete`` is never true while any store is plaintext.
* :func:`record_encrypted`: the persisted, non-secret record of the stores that were encrypted AND read back with the key, with the
  time. It holds store names and times only: no path, no key, no count.
* :func:`finish_pending`: encrypt the stores still pending, under the key the app holds. Run at the next unlock (the start-up upkeep)
  and by the encrypt route's retry. A store that fails stays pending and is said to be; the app stays usable.

An install that hit the old failure has no record at all; it is found the same way (an encrypted corpus beside a plaintext store)
and finished the same way, because the files, not the record, decide what is pending.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.database.file_identity import places
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger("database.at_rest_state")

#: The record's file name, beside the corpus. Store names and times only.
RECORD_NAME = "at_rest_encryption.json"
RECORD_VERSION = 1
#: How long the finish waits for work already in flight (a drain, a re-index batch) before leaving every store pending.
FINISH_QUIESCE_S = 60.0

#: The plaintext copy ``encrypt_database`` keeps beside each store ON PURPOSE (the operator's escape hatch, deleted by them once
#: they have unlocked). Named here so the status can say it is still on the disk.
_SNAPSHOT = re.compile(r"^pre-encrypt-[0-9]{8}T[0-9]{6}Z-(?P<store>.+)\Z")
#: The second name a replaced plaintext store keeps when a crash came between the swap and its overwrite (``encrypt_tool``). Not
#: wanted by anyone: it is overwritten and removed at the next unlock once its store reads as encrypted.
_RETIRED = re.compile(r"^(?P<store>.+)\.replaced-\d{8}T\d{6}Z$")


def stores(main: Path | None = None) -> list[tuple[str, Path]]:
    """The at-rest stores, in the order ``encrypt_all`` encrypts them: the corpus FIRST. The same resolvers ``encrypt_all`` uses
    (the custody log and its anchor book from ``data_dir()``), so the two can never disagree about a file. Row 1619: a lane is where the
    app opens it (``store.lane_path``: the data folder), which is not the library's folder when ``DATABASE_URL`` puts that elsewhere."""
    from src.paths import data_dir
    from src.versioned.lanes import all_lanes
    from src.versioned.store import lane_path

    if main is None:
        from src.api.unlock import main_db_path

        main = main_db_path()
    if main is None:
        return []
    out = [("corpus", main), ("custody", data_dir() / "custody_log.db"), ("anchors", data_dir() / "anchors.db")]
    out += [(f"lane:{spec.kind}", lane_path(spec.kind)) for spec in all_lanes()]
    return out


#: How many unused files are named: a folder somebody filled with such names must not fill the page.
MAX_BESIDE = 50


def beside_library(rows: list[tuple[str, Path]] | None = None) -> list[str]:
    """Row 1619: the names of :func:`_unused_beside`, for the person. The app does not use these files, so it neither encrypts nor
    counts them; they are named because they may be an older copy of the app's own data, or another program's. Copies
    come after stores, library parts last; past ``MAX_BESIDE`` names the list ends in "…"."""
    names = sorted({n for _folder, n in _unused_beside(stores() if rows is None else rows)}, key=lambda n: ("/" in n, n.startswith("pre-encrypt-"), n))
    return names if len(names) <= MAX_BESIDE else [*names[:MAX_BESIDE], "…"]


def _unused_beside(rows: list[tuple[str, Path]]) -> set[tuple[Path, str]]:
    """The unencrypted files beside a library kept outside the data folder that have the name of another store or of a library part, or
    of a copy an encryption makes of a store, and are not the app's own: ``(library folder, name)``, a part as ``corpus/<name>``. Which
    file or folder is the app's own is told by identity, never by its path alone (a folder can be reached by two paths). Headers only.
    Never raises."""
    if not rows:
        return set()
    stores_named = {os.path.normcase(p.name) for _name, p in rows[1:]}
    live = [at for _name, p in rows for at in places(p)]
    out = set()
    for folder, n in _names_beside(rows[:1]):
        copy = _SNAPSHOT.match(n) or _RETIRED.match(n)
        of = os.path.normcase(copy.group("store") if copy else n)
        if of not in stores_named:
            continue
        ours = (
            any(os.path.normcase(at.name) == of and _one_file(at.parent, folder) for at in live)  # a copy beside its own store
            if copy
            else any(_one_file(at, folder / n) for at in live)
        )
        if not ours and _read_header(folder / n)[0] == "plaintext":
            out.add((folder, n))
    for folder in {at.parent for at in places(rows[0][1])}:
        out |= {(folder, f"{SEGMENT_DIR}/{n}") for n in _unused_parts(folder / SEGMENT_DIR)}
    return out


def old_library(rows: list[tuple[str, Path]] | None = None) -> dict[str, Any] | None:
    """Row 1642: an unencrypted ``open_omniscience.db`` in the data folder that is not the library the app opens (``DATABASE_URL``
    names another file): ``path``, ``bytes`` (with its ``-wal``) and ``changed_at``. It may hold a whole library, and the app cannot
    know whether the person still needs it, so it is named and nothing here offers to delete it. Header only. Never raises."""
    from src.paths import data_dir

    rows = stores() if rows is None else rows
    try:
        at = data_dir() / "open_omniscience.db"
        if not rows or not at.is_file() or _one_file(at, rows[0][1]) or _read_header(at)[0] != "plaintext":
            return None
        st = at.stat()
        wal = at.with_name(at.name + "-wal")
        size = st.st_size + (wal.stat().st_size if wal.is_file() else 0)
    except OSError:  # the data folder, or the file, is not there any more
        return None
    return {"path": str(at), "bytes": size,
            "changed_at": datetime.fromtimestamp(st.st_mtime, UTC).isoformat(timespec="seconds")}


def _unused_parts(folder: Path) -> list[str]:
    """The unencrypted library parts in ``folder`` that are not the ones the app opens. Never raises."""
    from src.database.segment_open import RETIRED_RE, SEGMENT_NAME_RE, corpus_folder

    try:
        parts = corpus_folder()
        if _one_file(folder, parts):
            return []
        found = os.listdir(folder)
    except OSError:  # no such folder, or the data folder is not there
        return []
    return [
        n
        for n in found
        if (SEGMENT_NAME_RE.match(n) or RETIRED_RE.match(n))
        and os.path.isfile(folder / n)
        and not os.path.islink(folder / n)
        and not _one_file(folder / n, parts / n)
        and _read_header(folder / n)[0] == "plaintext"
    ]


def _one_file(a: Path, b: Path) -> bool:
    """Whether two paths lead to one file or folder. Where the file system gives no identity (inode 0) the answer is yes: a file that
    may be the app's own is never called unused. False when either is not there."""
    if os.path.realpath(a) == os.path.realpath(b):
        return True
    try:
        x, y = os.stat(a), os.stat(b)
    except OSError:
        return False
    return x.st_dev == y.st_dev and (x.st_ino == y.st_ino or 0 in (x.st_ino, y.st_ino))


def _record_path(main: Path) -> Path:
    return main.parent / RECORD_NAME


def _record_of(name: str, store: Path) -> Path:
    """The record that holds ``store``'s entry: the library's own (row 1619: the store may lie in another folder), when ``store`` is
    the file the app opens under that name; else the one beside ``store``."""
    if name == "corpus":
        return _record_path(store)
    try:
        rows = stores()
    except OSError:  # the data folder was erased, or its drive is not there
        rows = []
    return _record_path(rows[0][1] if any(n == name and _one_file(p, store) for n, p in rows) else store)


def read_record(main: Path | None = None) -> dict[str, Any]:
    """The record, or an empty one. Never raises: an unreadable record reads as empty, which only means the status has no times
    to show, since every state it reports is read from the files."""
    rows = stores(main)
    if not rows:
        return {"version": RECORD_VERSION, "stores": {}}
    return _read_record_at(_record_path(rows[0][1]))


_UNSET: Any = object()


def record_encrypted(name: str, main: Path | None = None, expect: Any = _UNSET) -> None:
    """Add ``name`` to the record, atomically and under the record's lock (``file_lock``, then ``atomic_replace``). Called only after the store was encrypted AND read
    back with the key. ``expect``: the store's :func:`_mark` taken BEFORE that keyed read (security reads, row 400); the entry is
    bound to the file only when the file is still that one, else (another file, or None: no mark could be taken) it carries no
    identity (never evidence). A failure to write is
    logged by class and never undoes the encryption: the status reads the files."""
    rows = stores(main)
    if not rows:
        return
    from src.safety.file_lock import atomic_replace, file_lock

    path = _record_path(rows[0][1])
    try:
        # Read, add and replace under the record's own lock (R176), so a second server's write cannot fall between the read and the swap.
        with file_lock(path):
            doc = read_record(rows[0][1])
            doc["stores"][name] = {"encrypted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "read_back_with_key": True}
            store = dict(rows).get(name)
            mark = _mark(store) if store is not None else None
            if mark is not None and expect is not _UNSET and mark != expect:
                mark = None  # another file at the name since the keyed read (or none could be taken before it): never evidence
            if mark is not None:  # R820 (4) / R828 (1): the identity of the file read back with the key, bound by a MAC (R789)
                doc["stores"][name].update(_bound_entry(doc, mark))
            atomic_replace(path, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
    except OSError as exc:
        log_failure(_LOG, "the at-rest record could not be written (the files still say which stores are encrypted)", exc)


#: R820 (4): the record's identity fields. A store's (device, inode) when it was read back with the app's key, never a secret; an
#: entry without them (a record from before R820) is never evidence (R755: additive).
_IDENT_KEYS = ("dev", "ino", "mac")
#: R820 (3): the most of the record the erase reads; a longer file is not the app's record.
RECORD_MAX_BYTES = 64 * 1024
#: R828 (3): the record and its lock are never carried by a backup, an export, a field-data file or a diagnostic bundle: every
#: writer of those takes named files only, and none names these (tests/test_at_rest_record_r828.py holds them to that).
NEVER_CARRIED = frozenset({RECORD_NAME, RECORD_NAME + ".lock"})
_NOTE_LOCK = threading.Lock()
#: The identities this process already wrote into the record (keyed) or checked against it (plaintext), so the hook on every new
#: pooled connection costs one ``stat`` and a set lookup after the first.
_NOTED_KEYED: set[tuple[int, int]] = set()
_NOTED_PLAIN: set[tuple[int, int]] = set()


def _mark(path: Path) -> tuple[int, int, bytes] | None:
    """The (device, inode, first 16 bytes) of the file at ``path``, all three from ONE descriptor (:func:`store_reader`, so a read
    never drops this process's locks: R789), so they cannot name two different files. The 16 bytes of an encrypted store are its
    SQLCipher salt: they stay in memory here and are NEVER written anywhere (R828 (1)); the record keeps only a MAC of them
    (:func:`_mac`). None when they cannot be read, are short, or are SQLite's own header. Never raises."""
    from src.database.connect import read_at, store_reader

    try:
        with store_reader(path) as fd:
            st = os.fstat(fd)
            head = read_at(fd, 16, 0)
    except Exception:  # noqa: BLE001 - no mark is "no evidence", never an error
        return None
    if len(head) < 16 or head == _SQLITE_MAGIC or not stat.S_ISREG(st.st_mode):
        return None
    return (st.st_dev, st.st_ino, bytes(head))


#: R828 (1): the record's own random binding key (hex), one per record, never derived from anything and never a secret of the
#: store: it only lets an entry be matched to a file's first 16 bytes without holding them.
BINDING_KEY_FIELD = "binding_key"


def _binding_key(doc: dict[str, Any]) -> bytes | None:
    raw = doc.get(BINDING_KEY_FIELD)
    if not isinstance(raw, str) or len(raw) != 64:
        return None
    try:
        return bytes.fromhex(raw)
    except ValueError:
        return None


def _mac(key: bytes, head: bytes) -> str:
    """R828 (1): HMAC-SHA-256 over the 16 bytes: matching needs the bytes, recovering them from it is not possible."""
    import hashlib
    import hmac

    return hmac.new(key, head[:16], hashlib.sha256).hexdigest()


def _bound_entry(doc: dict[str, Any], mark: tuple[int, int, bytes]) -> dict[str, Any]:
    """The identity fields of an entry for the file ``mark`` describes, under the record's binding key (made once, at random, the
    first time one is needed)."""
    import secrets

    key = _binding_key(doc)
    if key is None:
        key = secrets.token_bytes(32)
        doc[BINDING_KEY_FIELD] = key.hex()
    return {"dev": int(mark[0]), "ino": int(mark[1]), "mac": _mac(key, mark[2])}


def entry_names(entry: Any, mark: tuple[int, int, bytes] | None, doc: dict[str, Any]) -> bool:
    """R820 (1) / R828 (1): whether a record ``entry`` (of the record ``doc``) names the very file ``mark`` describes as read back
    with the key: the same device, inode AND a MAC of its first 16 bytes under the record's binding key. An entry without one (from
    before R828) is never evidence: the store is then said to look encrypted, and an erase rewrites it whole."""
    key = _binding_key(doc)
    if mark is None or key is None or not isinstance(entry, dict) or entry.get("read_back_with_key") is not True:
        return False
    dev, ino, mac = entry.get("dev"), entry.get("ino"), entry.get("mac")
    if type(dev) is not int or type(ino) is not int or not isinstance(mac, str) or len(mac) != 64:
        return False
    try:
        given = bytes.fromhex(mac)  # a crafted or damaged value (non-ASCII, not hex) is no match, never an error (security read 1)
    except ValueError:
        return False
    import hmac

    return (dev, ino) == (mark[0], mark[1]) and hmac.compare_digest(given, bytes.fromhex(_mac(key, mark[2])))


#: Fields an entry may never carry on disk (R828 (1)): ``head`` held page 1's first 16 bytes (the salt) in builds before R828, and
#: is dropped from EVERY entry whenever the record is read or written, so an upgraded install's record loses it on its next write.
_NEVER_KEPT = ("head",)


def _scrubbed(stores: Any) -> dict[str, Any]:
    if not isinstance(stores, dict):
        return {}
    return {str(k): {f: x for f, x in v.items() if f not in _NEVER_KEPT} for k, v in stores.items() if isinstance(v, dict)}


def _holds_legacy(raw: bytes | None) -> bool:
    """Whether the record's bytes still carry a field R828 forbids (an entry written before it)."""
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    stores = doc.get("stores") if isinstance(doc, dict) else None
    return isinstance(stores, dict) and any(isinstance(v, dict) and any(f in v for f in _NEVER_KEPT) for v in stores.values())


def _serialisable(doc: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"version": doc.get("version", RECORD_VERSION), "stores": _scrubbed(doc.get("stores", {}))}
    if _binding_key(doc) is not None:
        out[BINDING_KEY_FIELD] = doc[BINDING_KEY_FIELD]
    pending = _pending_entries(doc)
    if pending:
        out[PENDING_FIELD] = pending
    tokens = _run_tokens(doc)
    if tokens:
        out[RUN_TOKEN_FIELD] = tokens
    retired = _retired_entries(doc)
    if retired:
        out[RETIRED_FIELD] = retired
    pins = _pin_entries(doc)
    if pins:
        out[PIN_FIELD] = pins
    return out


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)  # by path: never an open and close of a store's file (R789)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _write_identity(name: str, path: Path, ident: tuple[int, int, bytes] | None) -> None:
    """Set (``ident``: a :func:`_mark`) or clear (None) the identity of ``name`` in the record, atomically and under its lock.
    Never raises."""
    from src.safety.file_lock import atomic_replace, file_lock

    try:
        with file_lock(path):
            doc = _read_record_at(path)
            entry = dict(doc["stores"].get(name) or {})
            if ident is None:
                # R828 (4): a file opened as plaintext (decrypted, or another file at the name) loses its entry whole
                if name not in doc["stores"] and not _holds_legacy(_record_bytes(path)):
                    return
                doc["stores"].pop(name, None)
                atomic_replace(path, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
                return
            else:
                entry.setdefault("encrypted_at", datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
                entry.update(read_back_with_key=True, **_bound_entry(doc, ident))
            doc["stores"][name] = entry
            atomic_replace(path, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
    except OSError as exc:
        log_failure(_LOG, "the at-rest record could not be written (the files still say which stores are encrypted)", exc)


def _scrub_legacy(path: Path) -> None:
    """Rewrite the record without the fields R828 forbids, when an entry from before it still carries one (security reads, R828
    (1)). Only an existing record is rewritten; never creates one; never raises. The record's earlier versions in freed disk blocks
    are beyond any rewrite (docs/SECURITY.md)."""
    from src.safety.file_lock import atomic_replace, file_lock

    if not _holds_legacy(_record_bytes(path)):
        return
    try:
        with file_lock(path):
            if _holds_legacy(_record_bytes(path)):
                atomic_replace(path, json.dumps(_serialisable(_read_record_at(path)), indent=1, sort_keys=True))
    except OSError as exc:
        log_failure(_LOG, "the at-rest record could not be rewritten", exc)


def library_name(real: Path) -> Path:
    """Row 1505: the name the app opens the library under when that name is a link to ``real``, else ``real``: the record lies
    beside the name, and a restore or a repair works on the real file. Never raises."""
    try:
        from src.api.unlock import main_db_path

        main = main_db_path()
        if main is not None and main.is_symlink() and places(main)[-1] == real.resolve():
            return main
    except Exception as exc:  # noqa: BLE001 - bookkeeping never fails a swap; an entry left behind names another file (no evidence)
        log_failure(_LOG, "the library's own name could not be looked up", exc, level=logging.DEBUG)
    return real


def forget(name: str, store: Path) -> None:
    """R828 (4): remove ``name``'s entry from the record beside its store ``store`` (the corpus or a lane, whose record is the
    corpus's: :func:`stores`), when that file was replaced (a restore, a repair, a rebuild switch) or erased. Its next keyed read
    records the new file again (:func:`note_main_open`, :func:`record_encrypted`); until then the store only LOOKS encrypted, which
    fails closed. Never creates the record or its folder (an erased folder stays erased: R802/R806); never opens a store file
    (R789); never raises."""
    path = _record_of(name, store)
    if _record_bytes(path) is None:
        return  # no record (or not the app's): nothing to remove, and nothing is made
    _write_identity(name, path, None)
    if name == "corpus":
        # R856 (3): the corpus file was replaced, so every pending delete the record names goes too: an intent that arrives with
        # a restored or swapped file is never finished without a person, whatever else matches.
        drop_pending_delete(store, pending_delete_nonces(store))
        drop_run_token(store)  # R862: a replaced file's token is not this run's


# --- R856 (1c): the source deletes this installation started ---------------------------------------------------------------

#: R856 (1c): the record's list of source deletes THIS installation started and has not finished, by the intent's random nonce
#: (``segment_delete``). Each entry binds the nonce to the corpus file the intent was written in: its (device, inode) and an
#: HMAC, under the record's binding key, of the nonce and the file's first 16 bytes (an encrypted corpus's salt, never stored;
#: a plaintext corpus's are SQLite's fixed header, so there the MAC binds the nonce and the file's kind only). The record never
#: travels (:data:`NEVER_CARRIED`), so an intent that arrives inside a copied, restored or imported shared file finds no entry.
PENDING_FIELD = "pending_deletes"
#: An intent's nonce: 32 lowercase hex digits (``secrets.token_hex(16)``).
_NONCE_RE = re.compile(r"\A[0-9a-f]{32}\Z")
#: At most this many pending deletes are kept, and a write that would take the record past :data:`RECORD_MAX_BYTES` is refused
#: (a longer record is not the app's, and would read as empty: security read 1).
_PENDING_MAX = 64


def _pending_entries(doc: Any) -> dict[str, dict[str, Any]]:
    """The well-formed pending-delete entries of ``doc``; anything malformed is dropped (it could never match)."""
    raw = doc.get(PENDING_FIELD) if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for nonce, e in raw.items():
        if not (isinstance(nonce, str) and _NONCE_RE.match(nonce) and isinstance(e, dict)):
            continue
        dev, ino, mac = e.get("dev"), e.get("ino"), e.get("mac")
        if type(dev) is int and type(ino) is int and isinstance(mac, str) and len(mac) == 64:
            out[nonce] = {"dev": dev, "ino": ino, "mac": mac}
    return dict(sorted(out.items())[:_PENDING_MAX])


def _head_mark(path: Path) -> tuple[int, int, bytes] | None:
    """(device, inode, first 16 bytes) of the regular file at ``path`` from ONE descriptor (:func:`store_reader`: no lock this
    process holds is dropped, R789). Unlike :func:`_mark` a plaintext header is kept: it is bound, never stored. None for a
    missing, short or non-regular file, or a filesystem that reports no inode. Never raises."""
    from src.database.connect import read_at, store_reader

    try:
        with store_reader(path) as fd:
            st = os.fstat(fd)
            head = read_at(fd, 16, 0)
    except Exception:  # noqa: BLE001 - no mark is "no evidence", never an error
        return None
    if len(head) < 16 or not stat.S_ISREG(st.st_mode) or not st.st_ino:
        return None
    return (st.st_dev, st.st_ino, bytes(head))


def _pending_mac(key: bytes, nonce: str, head: bytes) -> str:
    import hashlib
    import hmac

    return hmac.new(key, b"pending-delete\0" + nonce.encode("ascii") + b"\0" + head[:16], hashlib.sha256).hexdigest()


def note_pending_delete(main: Path, nonce: str) -> bool:
    """R856 (1c): record that this installation started the source delete ``nonce`` in the corpus at ``main``. Called BEFORE the
    intent is committed (an entry whose intent never committed names nothing). Returns False (nothing recorded, so the delete
    can only be finished by a person) when the file cannot be marked or the record cannot be written. Never raises."""
    if not (isinstance(nonce, str) and _NONCE_RE.match(nonce)):
        return False
    mark = _head_mark(main)
    if mark is None:
        return False
    import secrets

    from src.safety.file_lock import atomic_replace, file_lock

    path = _record_path(main)
    try:
        if not path.parent.is_dir():
            return False  # never makes the data folder (R802/R806)
        with file_lock(path):
            doc = _read_record_at(path)
            key = _binding_key(doc)
            if key is None:
                key = secrets.token_bytes(32)
                doc[BINDING_KEY_FIELD] = key.hex()
            pending = _pending_entries(doc)
            if len(pending) >= _PENDING_MAX and nonce not in pending:
                return False
            pending[nonce] = {"dev": int(mark[0]), "ino": int(mark[1]), "mac": _pending_mac(key, nonce, mark[2])}
            doc[PENDING_FIELD] = pending
            text = json.dumps(_serialisable(doc), indent=1, sort_keys=True)
            if len(text.encode("utf-8")) > RECORD_MAX_BYTES:
                return False
            atomic_replace(path, text)
        return True
    except Exception as exc:  # noqa: BLE001 - only the automatic finish depends on it: a person can still finish the delete
        log_failure(_LOG, "the at-rest record could not note a pending delete", exc, level=logging.DEBUG)
        return False


def pending_delete_names(main: Path, nonce: Any) -> bool:
    """R856 (1c): whether the record holds the delete ``nonce`` AND its entry names the very file at ``main`` now (the same device,
    inode and MAC of its first 16 bytes). Anything unreadable, missing or malformed is False. Never raises."""
    try:
        if not (isinstance(nonce, str) and _NONCE_RE.match(nonce)):
            return False
        doc = _read_record_at(_record_path(main))
        key = _binding_key(doc)
        entry = _pending_entries(doc).get(nonce)
        mark = _head_mark(main)
        if key is None or entry is None or mark is None:
            return False
        import hmac

        return (entry["dev"], entry["ino"]) == (mark[0], mark[1]) and hmac.compare_digest(
            bytes.fromhex(entry["mac"]), bytes.fromhex(_pending_mac(key, nonce, mark[2]))
        )
    except Exception:  # noqa: BLE001 - no evidence
        return False


def drop_pending_delete(main: Path, nonces: Any) -> None:
    """Remove the entries of the finished deletes ``nonces`` (one nonce or several). Never creates the record; never raises."""
    from src.safety.file_lock import atomic_replace, file_lock

    want = {nonces} if isinstance(nonces, str) else set(nonces)
    path = _record_path(main)
    if _record_bytes(path) is None or not want:
        return
    try:
        with file_lock(path):
            doc = _read_record_at(path)
            pending = _pending_entries(doc)
            if not want & pending.keys():
                return
            kept = dict(pending)
            for k in want:  # no filtered comprehension under the lock: its back-edge would sit outside the with (R162)
                kept.pop(k, None)
            doc[PENDING_FIELD] = kept
            if not doc[PENDING_FIELD]:
                doc.pop(PENDING_FIELD)
            atomic_replace(path, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - never raises; the (device, inode) check (d) still holds, and this is said loudly
        log_failure(_LOG, "the at-rest record could not drop pending deletes", exc)


def pending_delete_nonces(main: Path) -> frozenset[str]:
    """The nonces the record holds (to drop the entries whose intent is gone). Never raises."""
    try:
        return frozenset(_pending_entries(_read_record_at(_record_path(main))))
    except Exception:  # noqa: BLE001
        return frozenset()

# --- R1042 (row 1088): the record of a retired segment copy ------------------------------------------------------------------

#: R1042: a segment copy retired by a swap (``corpus/seg-<n>.db.old-<16 hex>``, written by ``segment_open.replace_segment``) is
#: removed automatically only when this field names it: the swap wrote the entry, bound to the retired file's own (device, inode)
#: (that, with the name's 64 random bits, is the binding; the MAC of its first 16 bytes under the record's binding key adds
#: little, since a plaintext SQLite file always starts with the same header, and no byte of the file is stored), with the name
#: and the (device, inode) of the segment file that replaced it. A ``.old-`` file with no entry, or one whose entry no longer names it, is only ever listed for the person.
RETIRED_FIELD = "retired_copies"
_RETIRED_NAME_RE = re.compile(r"\A(seg-[1-9][0-9]{0,3}\.db)\.old-[0-9a-f]{16}\Z")
_RETIRED_MAX = 64


def _retired_entries(doc: Any) -> dict[str, dict[str, Any]]:
    """The well-formed retired-copy entries of ``doc`` (name -> dev, ino, mac, replacement); anything malformed is dropped."""
    raw = doc.get(RETIRED_FIELD) if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, e in raw.items():
        m = _RETIRED_NAME_RE.match(name) if isinstance(name, str) else None
        if m is None or not isinstance(e, dict):
            continue
        dev, ino, mac, rep_ = e.get("dev"), e.get("ino"), e.get("mac"), e.get("replacement")
        rdev, rino = e.get("rep_dev"), e.get("rep_ino")
        if (type(dev) is int and type(ino) is int and isinstance(mac, str) and len(mac) == 64 and rep_ == m.group(1)
                and type(rdev) is int and type(rino) is int):
            out[name] = {"dev": dev, "ino": ino, "mac": mac, "replacement": rep_, "rep_dev": rdev, "rep_ino": rino}
    return dict(sorted(out.items())[:_RETIRED_MAX])


def _retired_mac(key: bytes, name: str, head: bytes) -> str:
    import hashlib
    import hmac

    return hmac.new(key, b"retired-copy\0" + name.encode("ascii") + b"\0" + head[:16], hashlib.sha256).hexdigest()


def note_retired(main: Path, retired: Path, replacement: tuple[int, int]) -> bool:
    """R1042: record that a swap of this installation retired the segment copy at ``retired`` (its name
    ``seg-<n>.db.old-<16 hex>``; the replacement is ``seg-<n>.db``, the file with (device, inode) ``replacement``), bound to
    that very file. Returns False (nothing recorded:
    the copy is then only listed for the person, never removed automatically) when the name is not a retired name, the file
    cannot be marked or the record cannot be written. Never raises."""
    name = retired.name
    if _RETIRED_NAME_RE.match(name) is None:
        return False
    mark = _head_mark(retired)
    if mark is None:
        return False
    import secrets

    from src.safety.file_lock import atomic_replace, file_lock

    path = _record_path(main)
    try:
        if not path.parent.is_dir():
            return False  # never makes the data folder (R802/R806)
        with file_lock(path):
            doc = _read_record_at(path)
            key = _binding_key(doc)
            if key is None:
                key = secrets.token_bytes(32)
                doc[BINDING_KEY_FIELD] = key.hex()
            entries = _retired_entries(doc)
            if len(entries) >= _RETIRED_MAX and name not in entries:
                return False
            entries[name] = {"dev": int(mark[0]), "ino": int(mark[1]), "mac": _retired_mac(key, name, mark[2]),
                             "replacement": name.split(".old-", 1)[0],
                             "rep_dev": int(replacement[0]), "rep_ino": int(replacement[1])}
            doc[RETIRED_FIELD] = entries
            text = json.dumps(_serialisable(doc), indent=1, sort_keys=True)
            if len(text.encode("utf-8")) > RECORD_MAX_BYTES:
                return False
            atomic_replace(path, text)
        return True
    except Exception as exc:  # noqa: BLE001 - without the entry the copy is listed for the person, never removed on its name
        log_failure(_LOG, "the at-rest record could not note a retired segment copy", exc, level=logging.DEBUG)
        return False


def retired_names(main: Path, retired: Path) -> tuple[int, int] | None:
    """R1042: when the record holds an entry for the retired copy's name AND it names the very file at ``retired`` now (the
    same device, inode and MAC of its first 16 bytes), the (device, inode) of the replacement the swap put in its place; else
    None (anything unreadable, missing or malformed). Never raises."""
    try:
        name = retired.name
        doc = _read_record_at(_record_path(main))
        key = _binding_key(doc)
        entry = _retired_entries(doc).get(name)
        mark = _head_mark(retired)
        if key is None or entry is None or mark is None:
            return None
        import hmac

        if (entry["dev"], entry["ino"]) == (mark[0], mark[1]) and hmac.compare_digest(
            bytes.fromhex(entry["mac"]), bytes.fromhex(_retired_mac(key, name, mark[2]))
        ):
            return (entry["rep_dev"], entry["rep_ino"])
        return None
    except Exception:  # noqa: BLE001 - no evidence
        return None


def drop_retired(main: Path, names: Any) -> None:
    """Remove the entries of the retired copies ``names`` (removed, or gone). Never creates the record; never raises."""
    from src.safety.file_lock import atomic_replace, file_lock

    want = {names} if isinstance(names, str) else set(names)
    path = _record_path(main)
    if _record_bytes(path) is None or not want:
        return
    try:
        with file_lock(path):
            doc = _read_record_at(path)
            entries = _retired_entries(doc)
            if not want & entries.keys():
                return
            kept = dict(entries)
            for k in want:  # no filtered comprehension under the lock: its back-edge would sit outside the with (R162)
                kept.pop(k, None)
            doc[RETIRED_FIELD] = kept
            atomic_replace(path, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - an entry left names a file that is gone: it can never match a new one's MAC
        log_failure(_LOG, "the at-rest record could not drop retired segment copies", exc)


def retired_entry_names(main: Path) -> frozenset[str]:
    """The retired-copy names the record holds. Never raises."""
    try:
        return frozenset(_retired_entries(_read_record_at(_record_path(main))))
    except Exception:  # noqa: BLE001
        return frozenset()


# --- R872 (row 536, stage 8; gate row 1081): the plaintext pins of an encrypt across the library's parts -------------------

#: R872 step 0: before an encrypt touches any file, each plaintext segment's (device, inode) is written here. Once the shared
#: file is ciphertext, a plaintext segment beside it is read only when its identity is its pin (``segment_open.open_segment``'s
#: ``plaintext_pin``), so a plaintext file put there later, with another inode, stays refused. No byte of the file and no salt
#: is stored (R828); the record is never in a backup. A pin goes once its segment is encrypted, proven and its plaintext
#: overwritten, or when no file with that identity is left.
PIN_FIELD = "plaintext_pins"
_PIN_NAME_RE = re.compile(r"\Aseg-[1-9][0-9]{0,3}\.db\Z")
_PIN_MAX = 10_000


def _pin_entries(doc: Any) -> dict[str, dict[str, int]]:
    raw = doc.get(PIN_FIELD) if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, int]] = {}
    for name, e in raw.items():
        if not isinstance(name, str) or _PIN_NAME_RE.match(name) is None or not isinstance(e, dict):
            continue
        dev, ino = e.get("dev"), e.get("ino")
        if type(dev) is int and type(ino) is int:
            out[name] = {"dev": dev, "ino": ino}
    return dict(sorted(out.items())[:_PIN_MAX])


def note_pins(main: Path, pins: dict[str, tuple[int, int]]) -> bool:
    """R872 step 0: write the pins ``{"seg-<n>.db": (device, inode)}`` (an entry already there for a name is replaced). False,
    with nothing written, when the record cannot be written: the encrypt is then refused before any file is touched."""
    from src.safety.file_lock import atomic_replace, file_lock

    want = {n: (int(i[0]), int(i[1])) for n, i in pins.items() if _PIN_NAME_RE.match(n)}
    if len(want) != len(pins):
        return False
    path = _record_path(main)
    try:
        if not path.parent.is_dir():
            return False
        with file_lock(path):
            doc = _read_record_at(path)
            entries = _pin_entries(doc)
            entries.update({n: {"dev": i[0], "ino": i[1]} for n, i in want.items()})
            doc[PIN_FIELD] = entries
            text = json.dumps(_serialisable(doc), indent=1, sort_keys=True)
            if len(text.encode("utf-8")) > RECORD_MAX_BYTES:
                return False
            atomic_replace(path, text)
        return True
    except Exception as exc:  # noqa: BLE001 - no pin, no encrypt
        log_failure(_LOG, "the at-rest record could not hold the plaintext pins", exc, level=logging.DEBUG)
        return False


def plaintext_pins_readable(main: Path) -> bool:
    """Whether the pins of the library at ``main`` can be told (row 1109): True when no record exists, or when it exists and
    its pins read; False when it exists and cannot be read, where :func:`plaintext_pins` answers ``{}``. Never raises."""
    try:
        path = _record_path(main)
        if not os.path.lexists(path):
            return True
        raw = _record_bytes(path)  # None for a link, a non-regular file, an oversized one or a failed read
        doc = json.loads(raw.decode("utf-8")) if raw else None
        return isinstance(doc, dict) and isinstance(doc.get("stores"), dict)
    except Exception:  # noqa: BLE001 - cannot tell
        return False


def plaintext_pins(main: Path) -> dict[str, tuple[int, int]]:
    """The pins the record holds, ``{"seg-<n>.db": (device, inode)}``. Never raises."""
    try:
        return {n: (e["dev"], e["ino"]) for n, e in _pin_entries(_read_record_at(_record_path(main))).items()}
    except Exception:  # noqa: BLE001
        return {}


def drop_pins(main: Path, names: Any) -> None:
    """Remove the pins of ``names``. Never creates the record; never raises."""
    from src.safety.file_lock import atomic_replace, file_lock

    want = {names} if isinstance(names, str) else set(names)
    path = _record_path(main)
    if _record_bytes(path) is None or not want:
        return
    try:
        with file_lock(path):
            doc = _read_record_at(path)
            entries = _pin_entries(doc)
            if not want & entries.keys():
                return
            kept = dict(entries)
            for k in want:  # no filtered comprehension under the lock (R162)
                kept.pop(k, None)
            doc[PIN_FIELD] = kept
            atomic_replace(path, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - a stale pin names an identity no new file can have while it is still in use
        log_failure(_LOG, "the at-rest record could not drop plaintext pins", exc)


# --- R862: the per-run token -------------------------------------------------------------------------------------------------

#: R862 (1): the run token the record holds beside the one the corpus file holds (``segment_delete.RUN_TOKEN_KEY``). Both are
#: replaced together at each clean close and at each start (:func:`begin_run_token`, then the file, then
#: :func:`commit_run_token`), and only while they still match, so a copy of the corpus file taken in an EARLIER run and put
#: back in place, even over the same inode, carries a token the record no longer holds. ``cur`` is the token both hold;
#: ``next`` is one a refresh is writing (a crash between the two writes leaves the file holding either, and both match). The
#: token is random, never page-1 bytes or a salt (R828); like the rest of the record it never travels (:data:`NEVER_CARRIED`)
#: and goes when the corpus file is replaced (:func:`forget`). LIMITS: a copy taken and put back within one run is accepted
#: (R862 (1)); so is one from the run before, for one more run, when the record's second write of a refresh failed (it then
#: still holds that run's token as ``cur`` beside ``next``); and the record sits in the data folder beside the corpus, so a
#: MANUAL copy of the whole folder put back over the live one brings its own record back, and only the generation check (b)
#: can then tell (the app's backups never carry the record).
RUN_TOKEN_FIELD = "run_token"


def _run_tokens(doc: Any) -> dict[str, str]:
    raw = doc.get(RUN_TOKEN_FIELD) if isinstance(doc, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if k in ("cur", "next") and isinstance(v, str) and _NONCE_RE.match(v)}


def run_token_matches(main: Path, token: Any) -> bool:
    """R862 (1): whether ``token`` (the corpus file's) is the record's current run token, or the one a refresh was writing.
    Anything missing or malformed is False. Never raises."""
    try:
        if not (isinstance(token, str) and _NONCE_RE.match(token)):
            return False
        tokens = _run_tokens(_read_record_at(_record_path(main)))
        import hmac

        return any(hmac.compare_digest(t, token) for t in tokens.values())
    except Exception:  # noqa: BLE001 - no evidence
        return False


def _write_run_tokens(main: Path, change: Callable[[dict[str, str]], dict[str, str] | None]) -> dict[str, str] | None:
    """Apply ``change`` to the record's run tokens under the record's lock; None when nothing was written. Never creates the
    record's folder (R802/R806); never raises."""
    from src.safety.file_lock import atomic_replace, file_lock

    path = _record_path(main)
    try:
        if not path.parent.is_dir():
            return None
        with file_lock(path):
            if not _record_rewritable(path):
                return None
            doc = _read_record_at(path)
            tokens = change(_run_tokens(doc))
            if tokens is None:
                return None
            doc[RUN_TOKEN_FIELD] = tokens
            text = json.dumps(_serialisable(doc), indent=1, sort_keys=True)
            if len(text.encode("utf-8")) > RECORD_MAX_BYTES:
                return None
            atomic_replace(path, text)
        return tokens
    except Exception as exc:  # noqa: BLE001 - only the automatic finish depends on it, and it fails closed
        log_failure(_LOG, "the at-rest record could not write the run token", exc, level=logging.DEBUG)
        return None


def _record_rewritable(path: Path) -> bool:
    """Whether a refresh may rewrite the record at ``path``: absent, or one the app reads as its own. A record that is there and
    unreadable (not JSON, past :data:`RECORD_MAX_BYTES`, not a regular file) is left as it is: rewriting it from the empty
    record every start and close would drop whatever it still held (security read 2 of part 2a)."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    raw = _record_bytes(path)
    if raw is None:
        return False
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    return isinstance(doc, dict) and isinstance(doc.get("stores"), dict)


def begin_run_token(main: Path, current: Any, *, resync: bool = False) -> str | None:
    """R862 (1), step one of a refresh: given the corpus file's token ``current`` (None when it holds none), note a new token
    as ``next`` and return it, for the caller to write into the file and then :func:`commit_run_token`. Refused (None) when the
    record holds a token and ``current`` is neither of them: the file was put back from an earlier run, and refreshing would
    make it look current. A record with no token yet (a first start, or after :func:`forget`) takes any file's, and so does
    ``resync`` (the caller found no open delete in the file, so a mismatch has nothing left to protect). Never raises."""
    import secrets

    new = secrets.token_hex(16)

    def change(tokens: dict[str, str]) -> dict[str, str] | None:
        if tokens and current not in tokens.values() and not resync:
            return None
        cur = current if current is not None and current in tokens.values() else tokens.get("cur")
        out = {"next": new}
        if cur is not None:
            out["cur"] = cur
        return out

    got = _write_run_tokens(main, change)
    return new if got is not None else None


def commit_run_token(main: Path, token: str) -> bool:
    """R862 (1), step two: the corpus file now holds ``token``, so it becomes the record's current one. Never raises."""

    def change(tokens: dict[str, str]) -> dict[str, str] | None:
        return {"cur": token} if tokens.get("next") == token else None

    return _write_run_tokens(main, change) is not None


def drop_run_token(main: Path) -> None:
    """The corpus file was replaced (:func:`forget`): its token means nothing now. Never creates the record; never raises."""
    if _record_bytes(_record_path(main)) is None:
        return

    def change(tokens: dict[str, str]) -> dict[str, str] | None:
        return {} if tokens else None

    _write_run_tokens(main, change)


def _record_bytes(path: Path) -> bytes | None:
    """The record's bytes, read the one way every reader takes (security reads, row 400): opened no-follow and non-blocking (a link,
    a FIFO or a device at its name is never read), a regular file only, at most :data:`RECORD_MAX_BYTES` (a longer one is not the
    app's). None for anything else. Never raises."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > RECORD_MAX_BYTES:
            return None
        chunks: list[bytes] = []
        got = 0
        while True:  # the guard-clause form (src/utils/interrupts.py; R161/R163)
            if got > RECORD_MAX_BYTES:
                break
            b = os.read(fd, RECORD_MAX_BYTES + 1 - got)
            if not b:
                break
            chunks.append(b)
            got += len(b)
        return b"".join(chunks) if got <= RECORD_MAX_BYTES else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_record_at(path: Path) -> dict[str, Any]:
    raw = _record_bytes(path)
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError, RecursionError):  # a crafted record never raises out of here (security reads, row 400)
        return {"version": RECORD_VERSION, "stores": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("stores"), dict):
        return {"version": RECORD_VERSION, "stores": {}}
    out: dict[str, Any] = {"version": RECORD_VERSION, "stores": _scrubbed(doc["stores"])}
    if _binding_key(doc) is not None:
        out[BINDING_KEY_FIELD] = doc[BINDING_KEY_FIELD]
    pending = _pending_entries(doc)
    if pending:
        out[PENDING_FIELD] = pending
    tokens = _run_tokens(doc)
    if tokens:
        out[RUN_TOKEN_FIELD] = tokens
    retired = _retired_entries(doc)
    if retired:
        out[RETIRED_FIELD] = retired
    pins = _pin_entries(doc)
    if pins:
        out[PIN_FIELD] = pins
    return out


def note_main_open(path: Path | str) -> None:
    """R820 (4): called after the app's own engine opened a connection on the corpus at ``path``. Opened with the app's key (a real
    keyed page read: :func:`src.database.connect.last_open_of`), its (device, inode) is written into the record once per process;
    opened as plaintext, an identity the record holds for it is removed. A failed write never fails the open. Never raises."""
    try:
        p = Path(path)
        ident = _identity(p)
        if ident is None:
            return
        from src.database.connect import last_open_of

        how = last_open_of(ident)
        if how is None:
            return  # no positive evidence either way (a disposal on another thread, say): the record is left as it is
        keyed = how == "keyed"
        with _NOTE_LOCK:
            if ident in (_NOTED_KEYED if keyed else _NOTED_PLAIN):
                return
        record = _record_path(p)
        _scrub_legacy(record)  # once per process and store: an upgraded install's record loses the salts older builds wrote
        if keyed:
            mark = _mark(p)
            if mark is None or mark[:2] != ident:
                return  # the file at the path is not the one just opened (or cannot be read): nothing is recorded on a guess,
                # and it is not marked as handled, so the next open tries again (security read, row 400)
            doc = _read_record_at(record)
            if not entry_names(doc["stores"].get("corpus"), mark, doc):
                _write_identity("corpus", record, mark)
        elif record.exists():
            entry = _read_record_at(record)["stores"].get("corpus") or {}
            # Whatever identity it names: the corpus at this path is plaintext now, so an older one (a replaced file whose inode
            # the file system may hand out again) is never evidence either (security read, row 396).
            if "dev" in entry or "ino" in entry:
                _write_identity("corpus", record, None)
        with _NOTE_LOCK:
            (_NOTED_KEYED if keyed else _NOTED_PLAIN).add(ident)
            (_NOTED_PLAIN if keyed else _NOTED_KEYED).discard(ident)
    except Exception as exc:  # noqa: BLE001 - bookkeeping never fails an open
        log_failure(_LOG, "the at-rest record could not be updated after an open", exc, level=logging.DEBUG)


#: R823: the record entry of a copy the app made of one of its stores, beside it (a pre-restore snapshot, a rebuild's kept file),
#: keyed by the copy's own file name; R826: a corpus segment's, by its name without ``.db``.
COPY_PREFIX = "copy:"
SEGMENT_PREFIX = "corpus:"


def copy_key(copy: Path | str) -> str:
    return COPY_PREFIX + Path(copy).name


def record_copy(copy: Path, source: Path, source_name: str) -> bool:
    """R823: write the record entry for ``copy``, a copy the app just made of its store ``source`` (``source_name`` in the
    record), ONLY when the source is proven keyed (this process holds it open under a key, or the record names its very file) AND
    the copy carries the source's own first 16 bytes, read from one descriptor each, behind a header that is not SQLite's. The
    entry is bound to the copy's own (device, inode) by a MAC (R828 (1)); no byte of either file is stored. The copy's name, place,
    size and the main store being encrypted are never evidence. Returns whether it was written; a failed write never fails the
    copy (it is then rewritten in full by an erase). Never raises."""
    try:
        smark, cmark = _mark(source), _mark(copy)
        if smark is None or cmark is None or smark[2] != cmark[2]:
            return False  # a plaintext file (SQLite's header) on either side, or another file: no entry
        from src.database.connect import opened_with_key

        record = _record_path(source)
        keyed = opened_with_key(smark[:2])
        if not keyed:
            doc = _read_record_at(record)
            keyed = entry_names(doc["stores"].get(source_name), smark, doc)
        if not keyed or Path(copy).parent != Path(source).parent:
            return False  # its record is the source's, beside it: a copy elsewhere has no entry
        if _record_bytes(record) is None:
            return False  # never creates the record (security reads, row 402): a keyed store has one from its encryption
        from src.safety.file_lock import atomic_replace, file_lock

        with file_lock(record):
            doc = _read_record_at(record)
            entry = {"encrypted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "read_back_with_key": True,
                     "copy_of": source_name}
            entry.update(_bound_entry(doc, cmark))
            doc["stores"][copy_key(copy)] = entry
            atomic_replace(record, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
        return True
    except Exception as exc:  # noqa: BLE001 - bookkeeping never fails the copy
        log_failure(_LOG, "the at-rest record could not name a copy (an erase rewrites it whole)", exc, level=logging.DEBUG)
        return False


def forget_copy(copy: Path) -> None:
    """R823 / R828 (4): the entry of ``copy`` goes when the copy is removed or replaced. Never creates the record; never
    raises."""
    record = _record_path(Path(copy))
    if _record_bytes(record) is None:
        return
    _write_identity(copy_key(copy), record, None)


#: R826: the one folder of the split corpus inside the data folder, and the only file name a segment may have there
#: (``src/safety/crypto_erase.py`` sweeps exactly these names).
SEGMENT_DIR = "corpus"
_SEGMENT_NAME = re.compile(r"^(seg-[1-9][0-9]{0,3})\.db\Z")  # \Z: "seg-1.db\n" is never a segment's name


def _segment_entry(path: Path | str, *, must_exist: bool) -> str | None:
    """The record key ``corpus:seg-<n>`` of the segment at ``path``, or None when the helper must refuse it: a name other than
    ``seg-<n>.db``, a link (or anything but a regular file with one name) at that name, or a file whose folder is not the data
    folder's own ``corpus`` folder (a link at the folder's name, or another folder, is refused; the comparison is by device and
    inode, so the spelling of the path does not matter). Nothing is opened. Never raises."""
    from src.paths import data_dir_path

    p = Path(path)
    m = _SEGMENT_NAME.match(p.name)
    if m is None:
        return None
    folder = data_dir_path() / SEGMENT_DIR
    try:
        fst = os.lstat(folder)
        pst = os.lstat(p.parent)
    except OSError:
        return None
    if not (stat.S_ISDIR(fst.st_mode) and stat.S_ISDIR(pst.st_mode)) or (fst.st_dev, fst.st_ino) != (pst.st_dev, pst.st_ino):
        return None
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return None if must_exist else SEGMENT_PREFIX + m.group(1)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or (must_exist and st.st_nlink != 1):
        return None
    return SEGMENT_PREFIX + m.group(1)


def record_segment(path: Path | str, main: Path | None = None) -> bool:
    """R826 / R828: write the record entry ``corpus:seg-<n>`` for the corpus segment at ``path`` (``<data>/corpus/seg-<n>.db``),
    bound to the file's own (device, inode) by a MAC of its first 16 bytes (no byte of the file is stored), in the record beside
    the main corpus ``main`` (default: the live one). Call it ONLY after the segment was read back with the key, and while that
    keyed connection is still open: the helper checks that this process holds the very file open under a key
    (``connect.opened_with_key``) and writes nothing otherwise. Refused (returns False, writes nothing): any name but
    ``seg-<n>.db``, a link at the name or at the ``corpus`` folder's name, a file with a second name, a file outside the data
    folder's ``corpus`` folder, a file whose first 16 bytes are SQLite's header. With an entry, an erase destroys the segment's
    page 1 and says "destroyed"; without one it rewrites the file whole. Returns whether it was written; never raises."""
    try:
        name = _segment_entry(path, must_exist=True)
        if name is None:
            return False
        if main is None:
            from src.api.unlock import main_db_path

            main = main_db_path()
        mark = _mark(Path(path))
        if main is None or mark is None:
            return False
        st = os.lstat(path)
        if (st.st_dev, st.st_ino) != mark[:2]:
            return False  # swapped between the look and the read
        from src.database.connect import opened_with_key

        if not opened_with_key(mark[:2]):
            return False  # never read back with the key by this process: no evidence, no entry
        from src.safety.file_lock import atomic_replace, file_lock

        record = _record_path(Path(main))
        if _record_bytes(record) is None:
            return False  # never creates the record: the corpus's encryption wrote it (record_encrypted)
        with file_lock(record):
            doc = _read_record_at(record)
            entry = {"encrypted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "read_back_with_key": True}
            entry.update(_bound_entry(doc, mark))
            doc["stores"][name] = entry
            atomic_replace(record, json.dumps(_serialisable(doc), indent=1, sort_keys=True))
        return True
    except Exception as exc:  # noqa: BLE001 - bookkeeping never fails the segment (an erase then rewrites it whole)
        log_failure(_LOG, "the at-rest record could not name a corpus segment (an erase rewrites it whole)", exc, level=logging.DEBUG)
        return False


def forget_segment(path: Path | str, main: Path | None = None) -> bool:
    """R826 / R828 (4): remove the entry ``corpus:seg-<n>`` of the segment at ``path`` when the segment is deleted, replaced or
    decrypted (call it before or after the file goes: a missing file is fine). Refused (returns False, changes nothing): any name
    but ``seg-<n>.db``, a link at the name or at the ``corpus`` folder's name, a path outside the data folder's ``corpus``
    folder. Never creates the record or a folder; never opens the segment; never raises."""
    try:
        name = _segment_entry(path, must_exist=False)
        if name is None:
            return False
        if main is None:
            from src.api.unlock import main_db_path

            main = main_db_path()
        if main is None:
            return False
        forget(name, Path(main))
        return True
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "the at-rest record could not drop a corpus segment", exc, level=logging.DEBUG)
        return False


def record_names_identity(raw: bytes | None, ident: tuple[int, int], head: bytes | None = None, name: str = "corpus") -> bool:
    """R820 (1)/(3): whether the record's bytes ``raw`` (read by the erase, no-follow, regular file only, at most
    :data:`RECORD_MAX_BYTES`) name the corpus at ``ident`` as encrypted and read back with the key. Anything else is False: no record,
    a malformed one, an entry without an identity (a record from before R820) or with another one."""
    if not raw or len(raw) > RECORD_MAX_BYTES:
        return False
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    stores = doc.get("stores") if isinstance(doc, dict) else None
    entry = stores.get(name) if isinstance(stores, dict) else None
    # Row 400 (security reads): the file's own first 16 bytes too, read through the erase's kept handle, so a file that took the
    # same inode later is never named by an older record.
    if head is None or len(head) < 16 or head[:16] == _SQLITE_MAGIC or not isinstance(doc, dict):
        return False
    return entry_names(entry, (int(ident[0]), int(ident[1]), bytes(head[:16])), doc)


def _names_beside(rows: list[tuple[str, Path]]) -> list[tuple[Path, str]]:
    out: list[tuple[Path, str]] = []
    for folder in sorted({at.parent for _name, p in rows for at in places(p)}):
        try:
            out += [(folder, entry.name) for entry in os.scandir(folder) if entry.is_file(follow_symlinks=False)]
        except OSError:
            continue
    return out


def _plaintext_snapshots(rows: list[tuple[str, Path]]) -> list[str]:
    """The plaintext copies on the disk beside the stores: the deliberate pre-encrypt snapshots, and any replaced store a crash left
    under its second name (removed at the next unlock)."""
    store_names = {at.name for _name, p in rows for at in places(p)}
    seen = set()
    not_ours = _unused_beside(rows)  # row 1619: named apart, never beside "shown as encrypted"
    for folder, n in _names_beside(rows):
        if (folder, n) in not_ours:
            continue
        m = _RETIRED.match(n)
        if _SNAPSHOT.match(n) or (m and m.group("store") in store_names):
            seen.add(n)
    return sorted(seen)


def remove_leftover_replaced(main: Path | None = None, *, key: str) -> int:
    """Overwrite and remove each ``<store>.replaced-<time>`` left by a crash between a store's swap and the overwrite of the file it
    replaced, ONLY when that store now reads as encrypted AND opens with ``key`` (otherwise the leftover may be the only readable
    copy, and it stays). Never raises; returns how many were removed."""
    from src.database.connect import is_encrypted_file
    from src.database.encrypt_tool import _table_counts_safe
    from src.safety.crypto_erase import _shred

    rows = stores(main)
    beside = {(at.parent, at.name): at for _name, p in rows for at in places(p)}
    removed = 0
    for folder, n in _names_beside(rows):
        m = _RETIRED.match(n)
        store = beside.get((folder, m.group("store"))) if m else None
        if store is None or is_encrypted_file(store) is not True:
            continue
        with contextlib.suppress(OSError):
            if os.path.samefile(store, folder / n):  # never overwrite the store itself through a second name
                continue
        try:
            _table_counts_safe(store, key)
        except Exception:  # noqa: BLE001 - a store that does not open with the key keeps every other copy beside it
            continue
        try:
            _seen, _overwritten, unlinked = _shred(folder / n, keyed=False)  # known by its name: R840
        except Exception as exc:  # noqa: BLE001 - a leftover that cannot be removed stays named in the status
            log_failure(_LOG, "a replaced plaintext store could not be removed", exc, level=logging.WARNING)
            continue
        removed += int(bool(unlinked))
    return removed


#: Why a store that is there could not be read (row 149). Fixed words, keyed in every locale; never the OS's own text, which can
#: name a path. A store in use right now is not unreadable: it reads ``busy`` (row 153).
UNREADABLE_REASONS = {
    "permission": "permission refused",
    "short_header": "the file is too short to be a database",
    "io": "a read error",
}
#: How long a status waits for a store swap in progress before it reports the stores' passphrase as not checked yet.
PROBE_WAIT_S = 0.5
#: The busy timeout of a probe's open, per page-size candidate: a store another connection holds reads as busy at once, never as a
#: wrong passphrase, and a probe never holds the swap of a store for long.
PROBE_BUSY_S = 0.25
_SQLITE_MAGIC = b"SQLite format 3\x00"
#: One status probe at a time, and never during a store's swap (``encrypt_store`` holds it around the swap): on Windows a probe's
#: connection open across ``os.replace`` would refuse the swap.
_PROBE_LOCK = threading.Lock()
#: (path, device, inode, size, mtime, key generation) -> the probe's answer. No key and nothing derived from one: the generation is a
#: counter. Size and mtime are in the key because a file rewritten in place (a copy over it) keeps its inode.
_probed: dict[tuple[Any, ...], dict[str, Any]] = {}


@contextlib.contextmanager
def probes_held() -> Iterator[None]:
    """Held by ``encrypt_store`` around a store's swap: no status probe has a connection open on a store while it is replaced."""
    with _PROBE_LOCK:
        yield


#: SQLite's "busy" and "locked" codes (primary: an extended code such as SQLITE_BUSY_SNAPSHOT is masked to them), and Windows'
#: sharing and lock violations: the store is in use right now (row 153).
_BUSY_SQLITE = (5, 6)
_BUSY_WINERROR = (32, 33)


def _is_busy(exc: BaseException | None) -> bool:
    """True for an error that says the store is in use right now (a lock another connection or program holds), never a fault."""
    code = getattr(exc, "sqlite_errorcode", None)
    return getattr(exc, "winerror", None) in _BUSY_WINERROR or (isinstance(code, int) and code & 0xFF in _BUSY_SQLITE)


def _reason(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return "permission"
    return "io"


def _header_file(path: Path):
    """The store's bytes through the descriptor kept for it (R789, ``connect.store_file``): a status read must never close a
    descriptor of its own on a store this process may hold, which would drop every lock the process has on it."""
    from src.database.connect import store_file

    return store_file(path)


def _read_header(path: Path) -> tuple[str, str | None]:
    """``(state, reason)`` from the file's first 16 bytes: ``absent`` (no file, or an empty one), ``plaintext``, ``encrypted`` (a
    header that is not SQLite's), ``busy`` (another program holds the file: try again), or ``unreadable`` with the reason, so a file
    that is there is never counted as absent."""
    try:
        with _header_file(path) as fh:
            head = fh.read(16)
    except FileNotFoundError:
        return "absent", None
    except OSError as exc:
        return ("busy", None) if _is_busy(exc) else ("unreadable", _reason(exc))
    if not head:
        return "absent", None
    if len(head) < 16:
        return "unreadable", "short_header"
    return ("plaintext" if head == _SQLITE_MAGIC else "encrypted"), None


def _cache_key(path: Path) -> tuple[Any, ...] | None:
    """The probe cache's key for ``path``, or None (not cached) when the file cannot be told apart from another: no stat, or a file
    system with no inode numbers."""
    from src.database.connect import key_generation

    try:
        st = os.stat(path)
    except OSError:
        return None
    if not st.st_ino:
        return None
    return (str(path), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, key_generation())


def _refused_the_key(exc: BaseException) -> bool:
    """A ``WrongPassphraseError`` whose cause is the key check (SQLite error 26, "not a database") or unknown, as against a file that
    was busy, could not be opened, or failed past page 1: only the first is "not this passphrase"."""
    return getattr(exc.__cause__, "sqlite_errorcode", None) in (None, 26)


def _refusal_of(exc: BaseException) -> dict[str, Any]:
    """What a ``WrongPassphraseError`` from the probe's open says, from its chained SQLite error: busy (5, 6), the key check (26 or
    unknown: not this passphrase), or anything else (a read error)."""
    if _is_busy(exc.__cause__):
        return {"state": "busy"}
    return {"state": "not_this_key"} if _refused_the_key(exc) else {"state": "unreadable", "reason": "io"}


def _probe(path: Path, key: str) -> dict[str, Any]:
    """Open an encrypted store READ-ONLY with ``key`` (lock held): ``encrypted`` with ``key_checked`` and the cipher when it opens,
    ``not_this_key`` when SQLCipher refuses the key (another passphrase, or a damaged file: the two read the same), or
    ``busy`` when another connection holds it (row 153: in use right now, never a fault or a wrong key), or ``unreadable`` with a
    reason. Read-only: the probe never creates a file that went missing, and never folds or removes a leftover log. Cached per file
    state and key generation; a busy or unreadable answer is not cached (it can pass)."""
    from src.database.connect import WrongPassphraseError, connect

    cache_key = _cache_key(path)
    hit = _probed.get(cache_key) if cache_key is not None else None
    if hit is not None:
        return dict(hit)
    out: dict[str, Any]
    try:
        conn = connect(path, key=key, check_same_thread=False, timeout=PROBE_BUSY_S, read_only=True)
    except WrongPassphraseError as exc:
        out = _refusal_of(exc)
    except OSError as exc:
        out = {"state": "busy"} if _is_busy(exc) else {"state": "unreadable", "reason": _reason(exc)}
    except Exception:  # noqa: BLE001 - the status never raises; what failed is said by class
        out = {"state": "unreadable", "reason": "io"}
    else:
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            ver = conn.execute("PRAGMA cipher_version").fetchone()
            # Security reads (row 400): a file swapped to plaintext between the header read and this open is opened by SQLite
            # itself, which has no cipher: never "encrypted" then, and never cached.
            out = ({"state": "encrypted", "key_checked": True, "cipher": ver[0]} if ver and ver[0]
                   else {"state": "unreadable", "reason": "io"})
        except Exception as exc:  # noqa: BLE001 - as above
            out = {"state": "busy"} if _is_busy(exc) else {"state": "unreadable", "reason": _reason(exc) if isinstance(exc, OSError) else "io"}
        finally:
            with contextlib.suppress(Exception):
                conn.close()
    if out["state"] in ("encrypted", "not_this_key") and cache_key is not None:
        if len(_probed) > 64:
            _probed.clear()
        _probed[cache_key] = dict(out)
    return out


def _evidence(name: str, path: Path, record: dict[str, Any]) -> str | None:
    """R821 (1)/(2): what makes a store with a header that is not SQLite's "encrypted" rather than "looks encrypted": ``"key"`` when
    this process read the very file under a key (the corpus: :func:`src.database.connect.opened_with_key`), ``"record"`` when this
    installation's record names its (device, inode) as read back with the key (R820), else None. The header alone never is. A
    ``stat``, a set lookup and, for the record, one 16-byte read through :func:`_mark`'s shared, held reader (never an open and
    close of the store's file: R789)."""
    ident = _identity(path)
    if ident is None:
        return None
    if name == "corpus":
        from src.database.connect import opened_with_key

        if opened_with_key(ident):
            return "key"
    return "record" if entry_names(record["stores"].get(name), _mark(path), record) else None


def claim_for(main: Path | None = None) -> str:
    """R821 (1)/(2)/(5): what may be SAID about the corpus at rest, for every line shown to a person or written to a report (the lock
    screen, the lock-state answer, the benchmark and performance reports): ``"encrypted"`` only with evidence (:func:`_evidence`: a
    keyed read held in this process, or this installation's record naming the very file), ``"looks_encrypted"`` for a header that is
    not SQLite's and nothing more, ``"plaintext"`` for SQLite's own header, ``"absent"``, or ``"unknown"`` (not read). Never the lock
    gate's control word: "unlocked-encrypted" says a key is held, not that it opened the file. A header read through the kept
    descriptor (R789), a ``stat`` and the record: no store is opened. Never raises."""
    return claim_with_evidence(main)[0]


def claim_with_evidence(main: Path | None = None) -> tuple[str, str | None]:
    """:func:`claim_for` and what it rests on: ``"key"``, ``"record"``, ``"header"`` (looks encrypted), or None (no claim of
    encryption). Never raises."""
    try:
        rows = stores(main)
        if not rows:
            return "unknown", None
        name, path = rows[0]
        state, _reason = _read_header(path)
        if state != "encrypted":
            return (state if state in ("plaintext", "absent") else "unknown"), None
        ev = _evidence(name, path, read_record(path))
        return ("encrypted", ev) if ev is not None else ("looks_encrypted", "header")
    except Exception:  # noqa: BLE001 - a claim that cannot be made is "unknown", never a guess
        return "unknown", None


def lock_state_claim(lock_state: str, main: Path | None = None) -> str:
    """The lock gate's word for a REPORT (R821 (5)): ``unlocked-encrypted`` only with evidence (:func:`claim_for`), else
    ``unlocked-looks-encrypted``; every other word as it is ("locked" says only that the app holds no key)."""
    if lock_state != "unlocked-encrypted":
        return lock_state
    return lock_state if claim_for(main) == "encrypted" else "unlocked-looks-encrypted"


def _with_evidence(row: dict[str, Any], name: str, path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """R821 (1): a row whose header is not SQLite's and that no key opened here is "encrypted" only with :func:`_evidence`, and says
    which; otherwise it is ``looks_encrypted`` ("looks encrypted; not yet checked with your key"), never "encrypted"."""
    if row["state"] != "encrypted":
        return row
    if row.get("key_checked") is True:
        row["evidence"] = "key"
        return row
    ev = _evidence(name, path, record)
    if ev is None:
        row["state"] = "looks_encrypted"
        row["evidence"] = "header"
    else:
        row["evidence"] = ev
    return row


def _store_row(name: str, path: Path, key: str | None, probe_ok: bool, record: dict[str, Any] | None = None) -> dict[str, Any]:
    record = record if record is not None else {"stores": {}}
    state, reason = _read_header(path)
    row: dict[str, Any] = {"store": name, "state": state}
    if reason is not None:
        row["reason"] = reason
    if state != "encrypted" or name == "corpus":
        # The corpus is the file the app is open with (an unlocked encrypted app opened it with the key it holds): it is not
        # opened a second time here, where a probe could straddle a swap of the library.
        return _with_evidence(row, name, path, record)
    if key is None or not probe_ok:
        row["key_checked"] = False
        return _with_evidence(row, name, path, record)
    row.update(_probe(path, key))
    if row["state"] in ("busy", "unreadable"):
        # The header says encrypted; only the check with the passphrase did not run to its end. Never "still unencrypted" (row 153).
        row["key_checked"] = False
    return _with_evidence(row, name, path, record)


def status(main: Path | None = None) -> dict[str, Any]:
    """The at-rest state of every store, by header read and, when a key is held, by opening each encrypted store with it (row
    149). A store's ``state`` is ``absent``, ``plaintext``, ``encrypted`` (``key_checked`` says whether the held passphrase was
    seen to open it), ``not_this_key`` (encrypted, but the held passphrase does not open it: another passphrase, or damaged) or
    ``busy`` (in use right now: try again, row 153) or ``unreadable`` with a ``reason`` (:data:`UNREADABLE_REASONS`). ``pending``
    names the stores still plaintext, or unreadable with no encrypted header, beside an encrypted corpus; ``busy`` names those in use
    right now (never pending: what they hold is not known yet); ``not_this_key`` names those the passphrase does not open, which
    nothing here encrypts or touches; ``unchecked`` names the encrypted stores the passphrase was not tried on to its end (no key
    held, a swap in progress, busy or a read error after the header); ``complete`` is true only when the corpus is encrypted, nothing
    is pending, busy or ``not_this_key``, no ``old_library`` lies in the data folder, and, when a key is held, nothing is ``unchecked``; ``plaintext_snapshots`` names the
    pre-encrypt copies still on the disk (plaintext until the operator deletes them), so "complete" is never read as "no plaintext
    anywhere". The key tried is always the passphrase the app holds (the probe cache is keyed by its generation, so no other key
    may be passed)."""
    from src.database.connect import get_passphrase

    rows = stores(main)
    key = get_passphrase()
    record = read_record(rows[0][1]) if rows else {"stores": {}}
    probe_ok = key is not None and _PROBE_LOCK.acquire(timeout=PROBE_WAIT_S)
    try:
        out_rows = _rows_of(rows, key, probe_ok, record)
    finally:
        if probe_ok:
            _PROBE_LOCK.release()
    for r in out_rows:
        r["recorded_at"] = (record["stores"].get(r["store"]) or {}).get("encrypted_at")
    corpus_encrypted = bool(out_rows) and out_rows[0]["state"] == "encrypted"
    pending = _pending_of(out_rows) if corpus_encrypted else []
    if corpus_encrypted and rows:
        from src.database.encrypt_segments import plaintext_parts

        pending += plaintext_parts(rows[0][1])  # R872: a part still plaintext beside the encrypted shared file
    busy = [r["store"] for r in out_rows if r["state"] == "busy"]
    not_this_key = [r["store"] for r in out_rows if r["state"] == "not_this_key"]
    unchecked = [r["store"] for r in out_rows if r.get("key_checked") is False]
    looks = [r["store"] for r in out_rows if r["state"] == "looks_encrypted"]
    old = old_library(rows)
    # With a key held, never said over a store it was not tried on (a swap in progress): "encrypted" by its header is not "encrypted
    # with yours". With no key held (locked) there is nothing to try: R821, a store is "encrypted" there only by this installation's
    # record, and one that only LOOKS encrypted (its header) keeps this false.
    all_stores = corpus_encrypted and not pending and not busy and not not_this_key and not looks and not (key is not None and unchecked)
    return {
        "corpus_encrypted": corpus_encrypted,
        # Row 1642: every store of the app is encrypted, but never "complete" while an unencrypted library it does not use lies in the
        # data folder.
        "complete": all_stores and not old,
        "stores_encrypted": all_stores,
        "looks_encrypted": looks,
        "key_held": key is not None,
        "pending": pending,
        "busy": busy,
        "not_this_key": not_this_key,
        "unchecked": unchecked,
        "stores": out_rows,
        "plaintext_snapshots": _plaintext_snapshots(rows),
        "export_leftovers": _export_leftovers(),
        "other_names": other_names(rows),
        "beside_library": beside_library(rows),  # row 1619: names only
        "old_library": old,  # row 1642: with its path, for the person at this computer
    }


def other_names(rows: list[tuple[str, Path]] | None = None) -> list[str]:
    """Row 1505 (3): the stores still unencrypted whose file has a second name on the disk (a hard link). An encryption replaces the
    file at the app's name only, so the other name keeps leading to the unencrypted one: said before the person confirms. Never raises."""
    out = []
    for name, path in stores() if rows is None else rows:
        try:
            if os.stat(path).st_nlink > 1 and _read_header(path)[0] == "plaintext":
                out.append(name)
        except OSError:
            continue
    return out


def _export_leftovers() -> list[str]:
    """Row 1048 (R1036, R1039): the ``<store>.enc-<time>`` copies an interrupted encryption left beside the stores, by file name."""
    from src.database import enc_leftover

    return enc_leftover.names()


def _pending_of(rows: list[dict[str, Any]]) -> list[str]:
    """Plaintext stores, and unreadable ones whose header was never read (an unreadable store with an encrypted header has
    ``key_checked`` false and is not pending: it is not "still unencrypted")."""
    return [r["store"] for r in rows if r["state"] == "plaintext" or (r["state"] == "unreadable" and "key_checked" not in r)]


def _rows_of(rows: list[tuple[str, Path]], key: str | None, probe_ok: bool, record: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """One row per store (a function of its own: the loop is not inside ``status``'s ``try``, R163)."""
    return [_store_row(name, path, key, probe_ok, record) for name, path in rows]


def prove_corpus(key: str, main: Path | None = None) -> bool:
    """R821 (1), the security reads (row 400): prove with ``key`` that the corpus is encrypted, when the status has no KEYED
    evidence of it (it only looks encrypted, or rests on the record alone), and record that very file. Under the probe lock: its
    mark (device, inode, first 16 bytes) is taken before and after a read-only keyed probe that bypasses the probe cache, and the
    record is written with THAT mark only when the two agree, so a swap of the corpus in between records nothing. Returns whether
    the corpus is proven (True at once when this process already holds a keyed read of it). Never raises."""
    if not key:
        return False
    try:
        rows = stores(main)
        if not rows:
            return False
        corpus = rows[0][1]
        from src.database.connect import opened_with_key

        ident = _identity(corpus)
        if ident is not None and opened_with_key(ident):
            return True
        if not _PROBE_LOCK.acquire(timeout=PROBE_WAIT_S):
            return False
        try:
            before = _mark(corpus)
            if before is None:
                return False
            cache_key = _cache_key(corpus)
            if cache_key is not None:
                _probed.pop(cache_key, None)  # a cached answer opens nothing: this one must open the file
            if _probe(corpus, key).get("state") != "encrypted" or _mark(corpus) != before:
                return False
            _write_identity("corpus", _record_path(corpus), before)
            return True
        finally:
            _PROBE_LOCK.release()
    except Exception as exc:  # noqa: BLE001 - not proven is "not proven", never an error here
        log_failure(_LOG, "the corpus could not be checked with the key", exc, key, level=logging.DEBUG)
        return False


def _corpus_needs_proof(st: dict[str, Any]) -> bool:
    rows = st.get("stores") or []
    return bool(rows) and rows[0].get("state") in ("encrypted", "looks_encrypted") and rows[0].get("evidence") != "key"


def finish_pending(key: str, main: Path | None = None, *, encrypt: Callable[..., dict] | None = None) -> dict[str, Any]:
    """Encrypt every store still pending under ``key`` (the key the app holds). Held as the encrypt route holds the machine: the
    exclusive window (collection stands aside), the work in flight waited for, then the write gate, the lane pools closed first, and
    the custody log's own append lock around its swap (``encrypt_store``). When the work in flight does not end, nothing is touched
    and every store stays pending for the next unlock or the encrypt button. Each store is its own step: one that fails is logged by class and stays pending, and the others
    go on. Returns ``{"finished": [...], "still_pending": [...]}``. Does nothing when the corpus is not encrypted (there is nothing
    to finish: a plaintext corpus is encrypted by the operator's own request, never here)."""
    from src.database import encrypt_tool
    from src.database.corpus_lease import wait_for_quiescence
    from src.database.writer import write_lock
    from src.scheduler.runner import exclusive_window

    st = status(main)
    if _corpus_needs_proof(st):
        # R821 (1), the security reads (row 400): nothing is finished under ``key`` until the key is shown to open the corpus here,
        # never on its header or on the record alone; a corpus that does not open with it finishes nothing.
        if not prove_corpus(key, main):
            return {"finished": [], "still_pending": list(st["pending"])}
        st = status(main)
    if st["corpus_encrypted"]:
        remove_leftover_replaced(main, key=key)
        from src.custody.wrap_keys import wrap_all

        wrap_all(key)  # row 1497: a signing key still in plain form beside an encrypted library
    if st["corpus_encrypted"] and st["busy"]:
        # A store in use right now is not pending, and may still be plaintext when its header could not be read: said, never skipped
        # silently. It is looked at again at the next unlock or encrypt.
        _LOG.warning("a store was in use and could not be checked (%s); it is looked at again next time", ", ".join(st["busy"]))
    if not st["corpus_encrypted"] or not st["pending"]:
        return {"finished": [], "still_pending": []}
    run = encrypt or encrypt_tool.encrypt_store
    paths = dict(stores(main))
    main_path = paths.get("corpus")
    parts_pending = [n for n in st["pending"] if n.startswith("corpus:seg-")]  # R872: the library's parts, finished apart
    store_pending = [n for n in st["pending"] if n in paths]
    finished: list[str] = []
    failed: list[str] = []
    with exclusive_window(resume_retries=0):
        held = wait_for_quiescence(FINISH_QUIESCE_S)
        if held:
            _LOG.warning("the other stores were not encrypted yet: work still in flight (%s); they stay pending", ", ".join(held))
            return {"finished": [], "still_pending": list(st["pending"])}
        with write_lock():
            encrypt_tool.dispose_lane_engines()
            if parts_pending and main_path is not None:
                from src.database import encrypt_segments

                parts_done, parts_left = encrypt_segments.finish(key, main_path)  # R872: the parts, with the encrypt's pins
                finished += parts_done
                failed += parts_left
            for name in store_pending:
                if paths[name].is_file() and encrypt_tool.room_refusal(name, paths[name]) is not None:
                    # A store is copied three times beside itself (the snapshot, the private copy the export reads since row 1020, then
                    # the encrypted copy) under the write gate: without the room for all three (its file and its write-ahead log, row 323) it would hold every save for hours and end on a full
                    # disk. The ONE check the operator's encrypt makes too (R793); a room that was not read refuses as well. It waits
                    # for the encrypt button, whose answer says which.
                    _LOG.warning("the %s store was not encrypted yet: no room for its copies, or the room was not read; it stays pending", name)
                    failed.append(name)
                    continue
                try:
                    # an automatic retry that fails before touching the store drops the snapshot it made (no copy per start)
                    run(name, paths[name], key, main=main, keep_snapshot_on_failure=False)
                except Exception as exc:  # noqa: BLE001 - one store's failure never blocks the others or the app
                    # R794: an unfinished plaintext copy that could not be removed is an error that names its path, never a warning.
                    left = isinstance(exc, encrypt_tool.SnapshotLeftOnDisk)
                    log_failure(
                        _LOG, f"the {name} store could not be encrypted yet; it stays pending", exc, key,
                        level=logging.ERROR if left else logging.WARNING,
                    )
                    failed.append(name)
                else:
                    finished.append(name)
    return {"finished": finished, "still_pending": failed}
