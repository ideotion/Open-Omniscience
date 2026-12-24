"""R872 (row 536, row 409 stage 8; gate row 1081 before the fast import is offered): "Encrypt my library" covers every part.

A library stored in several parts (the shared file plus ``corpus/seg-<n>.db``) is encrypted part by part under THE one
passphrase. The order and every crash point follow the design note (postgres-evaluation/ROW-536-encrypt-across-segments-
design-note.md, revised for R872 and its amendment):

0. Before any file is touched, room is checked for the shared file and the largest part, every registered part is opened
   with every reader check (one that cannot be opened refuses the whole run, nothing encrypted), and each plaintext part is
   pinned: its (device, inode), size and SHA-256 are written INTO THE SHARED FILE (``derived_meta``), which the next step
   encrypts, so from then on the pins are under the library's own authentication and a forged or reset at-rest record cannot
   name a file the library did not pin. A copy of the (device, inode) goes in the at-rest record, for the start-up recovery
   and the status only.
C. The shared file is encrypted as before (``encrypt_tool.encrypt_all``), then, one part at a time:
1. ``segment_open.rewrite_segment`` makes and verifies a ciphertext copy ``seg-<n>.db.rw-<16 hex>`` from the pinned plaintext.
2-3. ``segment_open.replace_segment(retire=True)`` renames the plaintext to ``seg-<n>.db.old-<16 hex>`` (one name at all times,
   never a hard link) and the copy to ``seg-<n>.db``, the folder synced after each; the swap records the retired copy and
   the identity of its replacement (R1042) and the new file's keyed evidence (R828).
4. The part is reopened with the key and every check.
5. The retired plaintext is overwritten in full with zeros, synced and removed (R815 wording: "overwritten").
6. The pin goes.

A stop between steps leaves each part either plaintext and pinned (it reads "unavailable" beside the encrypted shared file,
is listed as pending, and the same encrypt with the same passphrase, or the next unlock, finishes it, reading it only when its
identity, size and SHA-256 are still the pinned ones, checked again after the copy) or encrypted with its plaintext copy still
there and its pin kept (pending; the finish overwrites every copy with the pinned identity, whole or partly overwritten,
recorded or not, once the encrypted part opens with the key). A new file that did not open with the key is put aside and the
plaintext put back (:func:`segment_open.undo_replace`). A crash between the two renames leaves no file at the part's name and
the new copy beside it: the next start renames the pinned plaintext back (:func:`segment_open.recover_interrupted_encrypt`).
Limit: while a part is pending it is plaintext on the disk, as the whole library was before the encrypt.
No plaintext copy of a part is ever made; the shared file keeps its own pre-encrypt snapshot, which holds the shared file only.
The key goes to SQLCipher only as a bound value, and no path or key is in any message (part numbers only).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.monitoring import sentence
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: Fixed words, no path, no key. Said when the library is stored in several parts and this build may not rewrite them.
SPLIT_NEEDS_WRITES = (
    "Your library is stored in several parts, and this version cannot encrypt the other parts yet. Nothing was encrypted."
)
#: Said while an import is writing a part of the library.
SPLIT_LOADING = "An import is writing a part of your library. Encrypt it once the import has finished. Nothing was encrypted."
#: Said when one part cannot be opened before anything is touched: ``{n}`` is the part's number, ``{reason}`` the reader's.
PART_UNAVAILABLE = "Part {n} of your library could not be opened ({reason}), so nothing was encrypted."
#: Said while a backup, a restore or another encrypt works on the part files.
PARTS_BUSY = "A backup or restore is working on your library's files. Encrypt once it has finished. Nothing was encrypted."
#: Said when the list of parts in the library cannot be read.
REGISTRY_UNREAD = "The list of your library's parts could not be read, so nothing was encrypted."
#: Said beside the pending words for a part whose earlier copy is still on the disk (only the person removes one, R1042).
EARLIER_COPY_LEFT = ("An earlier, possibly unencrypted copy of part {n} of your library is still on the disk. Settings > "
                     "Storage lists it under earlier copies; delete it there once you no longer need it.")
#: Said when the record cannot hold the pins.
PINS_NOT_WRITTEN = "The app's at-rest record could not be written, so nothing was encrypted."


def store_name(seg_no: int) -> str:
    """The at-rest name of part ``seg_no`` (the record's key and the status's pending entry)."""
    return f"corpus:seg-{int(seg_no)}"


#: The ``derived_meta`` key prefix of a pin in the shared file (key ``encrypt_pin:seg-<n>.db``, a JSON value).
PIN_KEY = "encrypt_pin:"


@dataclass(frozen=True)
class Pin:
    dev: int
    ino: int
    size: int
    sha256: str

    @property
    def ident(self) -> tuple[int, int]:
        return (self.dev, self.ino)


@dataclass(frozen=True)
class Part:
    seg: Any  # segments.Segment
    pin: Pin | None  # the plaintext part's pin; None when the part's file is already encrypted
    leftover: Pin | None = None  # an encrypted part's pin still held: its plaintext copies are overwritten, then it goes
    skipped: str | None = None  # a resumed run's part that is not read now (its reason); it stays pending


def _digest(path: Path, ident: tuple[int, int]) -> tuple[int, str] | None:
    """(size, SHA-256) of the regular, single-named file at ``path`` read through a descriptor that is ``ident``; else None."""
    import hashlib
    import os
    import stat

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (st.st_dev, st.st_ino) != tuple(ident):
            return None
        h = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
        return size, h.hexdigest()
    except OSError:
        return None
    finally:
        os.close(fd)


def _connect(main: Path, key: str, *, write: bool = False) -> Any:
    from src.database.connect import connect, is_encrypted_file

    return connect(main, key=key if is_encrypted_file(main) else None, read_only=not write)


def _shared_pins(main: Path, key: str) -> dict[str, Pin]:
    import json

    from src.database.segment_open import SEGMENT_NAME_RE

    con = _connect(main, key)
    try:
        rows = con.execute("SELECT key, value FROM derived_meta WHERE key LIKE ?", (PIN_KEY + "%",)).fetchall()
    except Exception:  # noqa: BLE001 - no table: no pin
        rows = []
    finally:
        con.close()
    out: dict[str, Pin] = {}
    for k, v in rows:
        name = str(k)[len(PIN_KEY):]
        try:
            d = json.loads(v)
            pin = Pin(int(d["dev"]), int(d["ino"]), int(d["size"]), str(d["sha256"]))
        except Exception:  # noqa: BLE001 - a malformed pin pins nothing
            continue
        if SEGMENT_NAME_RE.match(name) and len(pin.sha256) == 64:
            out[name] = pin
    return out


def _write_shared_pins(main: Path, key: str, pins: dict[str, Pin]) -> bool:
    import json
    from datetime import UTC, datetime

    rows = [(PIN_KEY + n, json.dumps({"dev": p.dev, "ino": p.ino, "size": p.size, "sha256": p.sha256}, sort_keys=True),
             datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")) for n, p in sorted(pins.items())]
    try:
        con = _connect(main, key, write=True)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.executemany("INSERT OR REPLACE INTO derived_meta (key, value, updated_at) VALUES (?, ?, ?)", rows)
            con.execute("COMMIT")
        finally:
            con.close()
        return True
    except Exception as exc:  # noqa: BLE001 - no pin, no encrypt
        log_failure(_LOG, "the library could not hold the pins of its parts", exc, key, level=logging.WARNING)
        return False


def _drop_pin(main: Path, key: str, name: str) -> None:
    from src.database import at_rest_state

    try:
        con = _connect(main, key, write=True)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM derived_meta WHERE key = ?", (PIN_KEY + name,))
            con.execute("COMMIT")
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - a pin left names a file whose plaintext is gone: it matches no new file's digest
        log_failure(_LOG, "a part's pin could not be dropped from the library", exc, key, level=logging.DEBUG)
    at_rest_state.drop_pins(main, name)


def _registry(main: Path, key: str) -> list[Any]:
    from src.database import segments as sg
    from src.database.segment_open import SegmentSet

    if not main.is_file():
        return []
    con = _connect(main, key)
    try:
        return SegmentSet.wanted(sg.registry(con))
    finally:
        con.close()


def prepare(main: Path, key: str) -> list[Part]:
    """Step 0, inside ``segment_open.exclusive_files`` and the write gate, before the shared file is touched. Returns the parts
    to encrypt, oldest first ([] for a library in one file: nothing is opened, created or written). On a first run (the shared
    file still plaintext) raises ``EncryptToolError`` (or ``EncryptNoRoom``) with fixed words, nothing touched, when the shared
    file or the largest part has no room, a part cannot be opened, an import is writing, this build may not rewrite parts, or
    the pins cannot be written. On a resumed run (the shared file encrypted) a part that cannot be read through its pin is
    skipped and stays pending; the others go on."""
    from src.database import at_rest_state, segment_open, segment_write
    from src.database.connect import is_encrypted_file
    from src.database.encrypt_tool import EncryptNoRoom, EncryptToolError, room_refusal

    try:
        segs = sorted(_registry(main, key), key=lambda s: s.seg_no)
    except Exception as exc:  # noqa: BLE001 - a registry that cannot be read: fixed words, nothing touched
        log_failure(_LOG, "the library's list of parts could not be read for the encrypt", exc, key, level=logging.WARNING)
        raise EncryptToolError(REGISTRY_UNREAD) from None
    _forget_stale_pins(main, {s.file_name for s in segs})
    if not segs:
        return []
    try:
        segment_open.require_writes()  # this build may rewrite parts (the one switch)
    except segment_open.SegmentError:
        raise EncryptToolError(SPLIT_NEEDS_WRITES) from None
    if segment_write._BULK_LOADING or segment_write._STARTING:
        raise EncryptToolError(SPLIT_LOADING)
    resumed = is_encrypted_file(main) is True
    if not resumed:
        refused = room_refusal("corpus", main)  # the shared file's own room first, before any pin is written
        if refused is not None:
            raise EncryptNoRoom(refused)
    try:
        held = _shared_pins(main, key) if resumed else {}
    except Exception as exc:  # noqa: BLE001
        log_failure(_LOG, "the library's pins could not be read for the encrypt", exc, key, level=logging.WARNING)
        raise EncryptToolError(REGISTRY_UNREAD) from None
    parts = _checked_parts(segs, key, held, resumed)
    largest = _largest(parts)
    if largest is not None:
        refused = room_refusal(store_name(largest.seg.seg_no), segment_open.corpus_folder() / largest.seg.file_name)
        if refused is not None:
            raise EncryptNoRoom(refused)
    new = {p.seg.file_name: p.pin for p in parts if p.pin is not None and not resumed}
    if new:
        if not _write_shared_pins(main, key, new):
            raise EncryptToolError(PINS_NOT_WRITTEN)
        # The start-up recovery's and the status's copy: without it a crash between two renames could not be undone at start.
        if not at_rest_state.note_pins(main, {n: p.ident for n, p in new.items()}):
            raise EncryptToolError(PINS_NOT_WRITTEN)
    return parts


def _forget_stale_pins(main: Path, registered: set[str]) -> None:
    """The record's pins of parts that are no longer in the library and whose pinned file is gone (an erased part, a restore
    without it) are dropped, so the status does not wait for them for ever."""
    import os

    from src.database import at_rest_state, segment_open

    folder = segment_open.corpus_folder()
    try:
        idents = {(st.st_dev, st.st_ino) for st in (os.lstat(folder / n) for n in os.listdir(folder))}
    except OSError:
        return
    stale = [n for n, ident in at_rest_state.plaintext_pins(main).items() if n not in registered and ident not in idents]
    if stale:
        at_rest_state.drop_pins(main, stale)


def _largest(parts: list[Part]) -> Part | None:
    best: Part | None = None
    size = -1
    for p in parts:
        if p.pin is not None and p.skipped is None and p.pin.size > size:
            best, size = p, p.pin.size
    return best


def _checked_parts(segs: list[Any], key: str, pins: dict[str, Pin], resumed: bool) -> list[Part]:
    """Every part opened with every reader check. First run: a plaintext part as it is (and pinned), an encrypted one with the
    key; one that cannot be opened refuses the run. Resumed run: a plaintext part only when its identity, size and SHA-256 are
    its pin's; an encrypted one with the key; one that fails is skipped and stays pending."""
    from src.database.encrypt_tool import EncryptToolError

    out: list[Part] = []
    for seg in segs:
        try:
            out.append(_check_one(seg, key, pins, resumed))
        except _Skip as why:
            reason = str(why.reason)  # one of the module's fixed reason codes, never an error's words
            if not resumed:
                raise EncryptToolError(sentence.said(PART_UNAVAILABLE, n=seg.seg_no, reason=sentence.judged(reason))) from None
            _LOG.warning("part %d of the library was not encrypted now (%s); it stays pending", seg.seg_no, reason)
            out.append(Part(seg, None, skipped=reason))
    return out


class _Skip(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _check_one(seg: Any, key: str, pins: dict[str, Pin], resumed: bool) -> Part:
    from src.database import segment_open

    path = segment_open.corpus_folder() / seg.file_name
    ident = segment_open._identity_of_name(path)
    header = segment_open._header_of(path, ident) if ident is not None else None
    on_disk = segment_open._header_encrypted(header) if header is not None else None
    try:
        if on_disk is False:
            if resumed:
                pin = pins.get(seg.file_name)
                if pin is None or ident != pin.ident:
                    raise _Skip("not the file the encrypt pinned")
                if _digest(path, pin.ident) != (pin.size, pin.sha256):
                    raise _Skip("changed since the encrypt pinned it")
            else:
                got = _digest(path, ident) if ident is not None else None
                if got is None:
                    raise _Skip("unreadable")
                pin = Pin(ident[0], ident[1], got[0], got[1])  # type: ignore[index]
            segment_open.open_segment(seg, key=None, plaintext_pin=pin.ident).close()
            return Part(seg, pin)
        segment_open.open_segment(seg, key=key).close()
        return Part(seg, None, leftover=pins.get(seg.file_name))
    except segment_open.SegmentUnavailable as exc:
        raise _Skip(exc.reason) from None
    except _Skip:
        raise
    except Exception as exc:  # noqa: BLE001 - one part that cannot be read: refused (first run) or skipped (resumed)
        log_failure(_LOG, "a library part could not be opened for the encrypt", exc, key, level=logging.DEBUG)
        raise _Skip("unreadable") from None


def run(parts: list[Part], key: str, main: Path, reports: dict, reasons: list[str]) -> list[str]:
    """Steps 1-6 for each part, inside ``exclusive_files`` and the write gate, after the shared file is encrypted with ``key``.
    A part that fails stays as it was (plaintext and pinned, or encrypted with its plaintext copy pinned) and is named in the
    returned pending list; the others go on. A function with the loop and nothing around it (R162)."""
    pending: list[str] = []
    for part in parts:
        name = store_name(part.seg.seg_no)
        try:
            reports[name] = _one(part, key, main)
            if reports[name].get("pending"):
                pending.append(name)
        except Exception as exc:  # noqa: BLE001 - one part's failure must not hide the others or the encrypted library
            log_failure(_LOG, f"part {part.seg.seg_no} of the library could not be encrypted yet; it stays pending", exc, key,
                        level=logging.WARNING)
            pending.append(name)
        if name in pending and (reports.get(name) or {}).get("earlier_copy"):
            reasons.append(EARLIER_COPY_LEFT.format(n=part.seg.seg_no))
        elif name in pending:
            reasons.append(f"Part {part.seg.seg_no} of your library was not encrypted yet; the same encrypt finishes it.")
    return pending


def _one(part: Part, key: str, main: Path) -> dict:
    from src.database import segment_open

    seg = part.seg
    if part.skipped is not None:
        return {"status": "pending", "pending": True, "reason": part.skipped}
    if part.pin is None:
        # Already ciphertext (a resumed run): proven with the key and every check, its evidence written (R828), then every
        # plaintext copy with its pin's identity overwritten and removed, and only then the pin dropped.
        con = segment_open.open_segment(seg, key=key)
        try:
            segment_open.record_keyed(seg, segment_open.corpus_folder() / seg.file_name, key)
        finally:
            con.close()
        if part.leftover is not None:
            if not segment_open.erase_pinned_copies(seg.file_name, part.leftover.ident):
                return {"status": "encrypted", "pending": True, "plaintext": "still there, pending"}
            _drop_pin(main, key, seg.file_name)
            if not segment_open.earlier_copies_of(seg.file_name):
                return {"status": "encrypted", "plaintext": "overwritten and removed"}
        if segment_open.earlier_copies_of(seg.file_name):
            return {"status": "skipped", "pending": True, "reason": "earlier copy", "earlier_copy": True}
        return {"status": "skipped", "reason": "already encrypted"}
    pin = part.pin
    rw = segment_open.rewrite_segment(seg, key_from=None, key_to=key, plaintext_pin=pin.ident)
    path = segment_open.corpus_folder() / seg.file_name
    if _digest(path, pin.ident) != (pin.size, pin.sha256):
        # The plaintext changed while it was copied: the copy is not of the pinned content. Left for the leftover sweep.
        raise RuntimeError("the part changed while it was copied")
    # A join or an earlier encrypt may have ended a moment ago: its plaintext copies go while this file still vouches for them.
    segment_open.erase_copies_replaced_by(seg.file_name, pin.ident)
    try:
        retired = segment_open.replace_segment(rw, key=key, retire=True)
        recorded = True
    except segment_open.ReplacedNotRecorded as nr:
        retired, recorded = nr.retired, False
    if retired is None:
        raise RuntimeError("the part was not retired")
    try:
        segment_open.open_segment(seg, key=key).close()  # step 4: the new file, with the key and every check
    except Exception:
        segment_open.undo_replace(seg, retired, pin.ident)  # never left with only an unproven file at the name
        raise
    done = segment_open.erase_retired(retired, pin.ident)
    if done == "removed":
        _drop_pin(main, key, seg.file_name)
    out: dict[str, Any] = {"status": "encrypted", "plaintext": "overwritten and removed" if done == "removed" else
                           "overwritten, a name still there" if done == "overwritten" else "still there, pending"}
    if done != "removed":
        out["pending"] = True  # its pin stays: the finish overwrites the copy and drops it
    elif segment_open.earlier_copies_of(seg.file_name):
        out.update(pending=True, earlier_copy=True)  # one no record vouches for: the person's to delete, and said
    if not recorded:
        out["record"] = "not written"
    return out


def parts_may_hold_plaintext(main: Path) -> bool:
    """Whether the parts of the library at ``main`` cannot be shown free of plaintext (row 1109, for a caller that must
    refuse unless they are): a parts folder that exists but cannot be listed, an at-rest record that exists but cannot be
    read (its pins could not be told), or any part :func:`plaintext_parts` names. Answers True when any of these reads
    raises."""
    from src.database import at_rest_state

    try:
        folder = main.parent / at_rest_state.SEGMENT_DIR
        if folder.exists():
            os.listdir(folder)  # raises when the folder cannot be listed: plaintext_parts would read that as no parts
        if not at_rest_state.plaintext_pins_readable(main):
            return True  # a record that exists but cannot be read may name a pinned plaintext copy
        return bool(plaintext_parts(main))
    except Exception:  # noqa: BLE001 - cannot tell: not shown free
        return True


def plaintext_parts(main: Path) -> list[str]:
    """The at-rest names of the parts that may still hold plaintext beside an encrypted shared file, for the status: a part
    file whose header is plaintext or could not be read, a retired copy (``.old-``) whose header is plaintext or could not be
    read, and a part the at-rest record still pins (its plaintext is not known to be gone). One listing and the first bytes
    of each file; no driver opens anything. Never raises."""
    import os

    from src.database import at_rest_state, segment_open

    found: set[int] = set()
    folder = main.parent / at_rest_state.SEGMENT_DIR  # the parts of THIS library
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        names = []
    for n in names:
        m = segment_open.SEGMENT_NAME_RE.match(n)
        r = segment_open.RETIRED_RE.match(n)
        if r is not None:
            found.add(int(r.group(1).split(".")[0].split("-")[1]))  # an earlier copy: the part as it was, possibly plaintext
        elif m is not None and _may_be_plaintext(folder / n):
            found.add(int(n.split(".")[0].split("-")[1]))
    for part in at_rest_state.plaintext_pins(main):
        found.add(int(part.split(".")[0].split("-")[1]))
    return [store_name(n) for n in sorted(found)]


def _may_be_plaintext(path: Path) -> bool:
    """Whether the part file at ``path`` may hold plaintext: its header is not an encrypted one, or could not be read.

    R789 (row 1109): on POSIX the header is read through :func:`connect.store_reader` at an explicit offset and no
    descriptor on the part is closed here, since ``segment_open`` may hold connections, and their locks, on it; closing
    any descriptor on a file drops every lock this process holds on it. A link is never followed (said to be pending);
    a file that is not a regular one is not the app's (the opener refuses it; the erase covers the folder). Windows has
    no such locks, and reads as it always did."""
    import stat

    from src.database import connect as connect_mod
    from src.database import segment_open

    try:
        st = os.lstat(path)
    except OSError:
        return True  # unread: said to be pending, never "complete" on a guess
    if stat.S_ISLNK(st.st_mode):
        return True
    if not stat.S_ISREG(st.st_mode):
        return False
    if os.name == "nt":
        try:
            with open(path, "rb") as fh:
                return segment_open._header_encrypted(fh.read(100)) is not True
        except Exception:  # noqa: BLE001
            return True
    try:
        with connect_mod.store_reader(path) as fd:
            head = connect_mod.read_at(fd, 100, 0)
            got = os.fstat(fd)
        if (got.st_dev, got.st_ino) != (st.st_dev, st.st_ino):
            return True  # the name led to another file by the time of the read: not shown free
        return segment_open._header_encrypted(head) is not True
    except Exception:  # noqa: BLE001
        return True


def finish(key: str, main: Path) -> tuple[list[str], list[str]]:
    """The unlock-time finish (``at_rest_state.finish_pending``, R742) for the parts still plaintext beside the encrypted
    shared file: the same steps as the encrypt, with the pins it wrote. Inside the write gate. Returns (finished, still pending).
    Never raises."""
    from src.database import segment_open

    try:
        with segment_open.exclusive_files():
            parts = prepare(main, key)
            reports: dict = {}
            reasons: list[str] = []
            pending = run(parts, key, main, reports, reasons)
        return _done_of(parts, pending, reports), pending
    except Exception as exc:  # noqa: BLE001 - tried again at the next unlock or by the encrypt button
        log_failure(_LOG, "the library's parts could not be encrypted yet; they stay pending", exc, key, level=logging.WARNING)
        return [], plaintext_parts(main)


def _done_of(parts: list[Part], pending: list[str], reports: dict) -> list[str]:
    return [store_name(p.seg.seg_no) for p in parts if store_name(p.seg.seg_no) not in pending
            and (reports.get(store_name(p.seg.seg_no)) or {}).get("status") == "encrypted"]
