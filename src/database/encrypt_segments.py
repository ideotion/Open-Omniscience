"""R872 (row 536, row 409 stage 8; gate row 1081 before the fast import is offered): "Encrypt my library" covers every part.

A library stored in several parts (the shared file plus ``corpus/seg-<n>.db``) is encrypted part by part under THE one
passphrase. The order and every crash point follow the design note (postgres-evaluation/ROW-536-encrypt-across-segments-
design-note.md, revised for R872 and its amendment):

0. Before any file is touched, every registered part is opened with every reader check (one that cannot be opened refuses
   the whole run, nothing encrypted), room is checked for the largest, and each plaintext part's (device, inode) is pinned in
   the at-rest record (:func:`src.database.at_rest_state.note_pins`).
C. The shared file is encrypted as before (``encrypt_tool.encrypt_all``), then, one part at a time:
1. ``segment_open.rewrite_segment`` makes and verifies a ciphertext copy ``seg-<n>.db.rw-<16 hex>`` from the pinned plaintext.
2-3. ``segment_open.replace_segment(retire=True)`` renames the plaintext to ``seg-<n>.db.old-<16 hex>`` (one name at all times,
   never a hard link) and the copy to ``seg-<n>.db``, the folder synced after each; the swap records the retired copy and
   the identity of its replacement (R1042) and the new file's keyed evidence (R828).
4. The part is reopened with the key and every check.
5. The retired plaintext is overwritten in full with zeros, synced and removed (R815 wording: "overwritten").
6. The pin goes.

A stop between steps leaves each part either plaintext and pinned (it reads "unavailable" beside the encrypted shared file,
is listed as pending, and the same encrypt with the same passphrase finishes it) or encrypted with its retired copy recorded
(the start-up sweep overwrites and removes it once the new file has opened, R1042). A crash between the two renames leaves no
file at the part's name: the next start renames the pinned plaintext back (:func:`segment_open.recover_interrupted_encrypt`).
No plaintext copy of a part is ever made; the shared file keeps its own pre-encrypt snapshot, which holds the shared file only.
The key goes to SQLCipher only as a bound value, and no path or key is in any message (part numbers only).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
#: Said when the record cannot hold the pins.
PINS_NOT_WRITTEN = "The app's at-rest record could not be written, so nothing was encrypted."


def store_name(seg_no: int) -> str:
    """The at-rest name of part ``seg_no`` (the record's key and the status's pending entry)."""
    return f"corpus:seg-{int(seg_no)}"


@dataclass(frozen=True)
class Part:
    seg: Any  # segments.Segment
    pin: tuple[int, int] | None  # None: the part's file is already encrypted (a resumed run)


def _registry(main: Path, key: str | None) -> list[Any]:
    from src.database import segments as sg
    from src.database.connect import connect, is_encrypted_file
    from src.database.segment_open import SegmentSet

    if not main.is_file():
        return []
    con = connect(main, key=key if is_encrypted_file(main) else None, read_only=True)
    try:
        return SegmentSet.wanted(sg.registry(con))
    finally:
        con.close()


def prepare(main: Path, key: str) -> list[Part]:
    """Step 0, inside ``segment_open.exclusive_files`` and the write gate, before the shared file is touched. Returns the parts
    to encrypt, oldest first ([] for a library in one file: nothing is opened, created or written). Raises
    ``EncryptToolError`` (or ``EncryptNoRoom``) with fixed words, nothing touched, when a part cannot be opened, there is no room
    for the largest, an import is writing, this build may not rewrite parts, or the pins cannot be written."""
    from src.database import at_rest_state, segment_open, segment_write
    from src.database.encrypt_tool import EncryptNoRoom, EncryptToolError, room_refusal

    segs = sorted(_registry(main, key), key=lambda s: s.seg_no)
    if not segs:
        return []
    try:
        segment_open.require_writes()  # this build may rewrite parts (the one switch)
    except segment_open.SegmentError:
        raise EncryptToolError(SPLIT_NEEDS_WRITES) from None
    if segment_write._BULK_LOADING or segment_write._STARTING:
        raise EncryptToolError(SPLIT_LOADING)
    pins = at_rest_state.plaintext_pins(main)
    parts = _checked_parts(segs, key, pins)
    largest = _largest(parts)
    if largest is not None:
        refused = room_refusal(store_name(largest.seg.seg_no), segment_open.corpus_folder() / largest.seg.file_name)
        if refused is not None:
            raise EncryptNoRoom(refused)
    new = {p.seg.file_name: p.pin for p in parts if p.pin is not None}
    if new and not at_rest_state.note_pins(main, new):
        raise EncryptToolError(PINS_NOT_WRITTEN)
    return parts


def _largest(parts: list[Part]) -> Part | None:
    import os

    from src.database import segment_open

    best, size = None, -1
    for p in parts:
        if p.pin is None:
            continue
        try:
            n = os.lstat(segment_open.corpus_folder() / p.seg.file_name).st_size
        except OSError:
            n = 0
        if n > size:
            best, size = p, n
    return best


def _checked_parts(segs: list[Any], key: str, pins: dict[str, tuple[int, int]]) -> list[Part]:
    """Every part opened with every reader check: a plaintext one beside a plaintext shared file as it is, beside an encrypted
    one only through its pin (a resumed run); an encrypted one with the key. One that cannot be opened refuses the run."""
    from src.database import segment_open
    from src.database.encrypt_tool import EncryptToolError

    out: list[Part] = []
    for seg in segs:
        path = segment_open.corpus_folder() / seg.file_name
        ident = segment_open._identity_of_name(path)
        header = segment_open._header_of(path, ident) if ident is not None else None
        on_disk = segment_open._header_encrypted(header) if header is not None else None
        pin = None
        try:
            if on_disk is False:
                pin = pins.get(seg.file_name) if segment_open._shared_is_encrypted() else ident
                segment_open.open_segment(seg, key=None, plaintext_pin=pin).close()
            else:
                segment_open.open_segment(seg, key=key).close()
        except segment_open.SegmentUnavailable as exc:
            raise EncryptToolError(PART_UNAVAILABLE.format(n=seg.seg_no, reason=exc.reason)) from None
        except Exception as exc:  # noqa: BLE001 - one part that cannot be read refuses the run, nothing touched
            log_failure(_LOG, "a library part could not be opened before the encrypt", exc, key, level=logging.DEBUG)
            raise EncryptToolError(PART_UNAVAILABLE.format(n=seg.seg_no, reason="unreadable")) from None
        out.append(Part(seg, pin if on_disk is False else None))
    return out


def run(parts: list[Part], key: str, main: Path, reports: dict, reasons: list[str]) -> list[str]:
    """Steps 1-6 for each part, inside ``exclusive_files`` and the write gate, after the shared file is encrypted with ``key``.
    A part that fails stays as it was (plaintext and pinned, or encrypted with its retired copy recorded) and is named in the
    returned pending list; the others go on. A function with the loop and nothing around it (R162)."""
    pending: list[str] = []
    for part in parts:
        name = store_name(part.seg.seg_no)
        try:
            reports[name] = _one(part, key, main)
        except Exception as exc:  # noqa: BLE001 - one part's failure must not hide the others or the encrypted library
            log_failure(_LOG, f"part {part.seg.seg_no} of the library could not be encrypted yet; it stays pending", exc, key,
                        level=logging.WARNING)
            reasons.append(f"Part {part.seg.seg_no} of your library was not encrypted yet; the same encrypt finishes it.")
            pending.append(name)
    return pending


def _one(part: Part, key: str, main: Path) -> dict:
    from src.database import at_rest_state, segment_open

    seg = part.seg
    if part.pin is None:
        # Already ciphertext (a resumed run): proven with the key and every check, and its evidence written (R828).
        con = segment_open.open_segment(seg, key=key)
        try:
            segment_open.record_keyed(seg, segment_open.corpus_folder() / seg.file_name, key)
        finally:
            con.close()
        at_rest_state.drop_pins(main, seg.file_name)
        return {"status": "skipped", "reason": "already encrypted"}
    rw = segment_open.rewrite_segment(seg, key_from=None, key_to=key, plaintext_pin=part.pin)
    try:
        retired = segment_open.replace_segment(rw, key=key, retire=True)
        recorded = True
    except segment_open.ReplacedNotRecorded as nr:
        retired, recorded = nr.retired, False
    segment_open.open_segment(seg, key=key).close()  # step 4: the new file, with the key and every check
    done = segment_open.erase_retired(retired, part.pin) if retired else "untouched"
    if done == "removed":
        at_rest_state.drop_pins(main, seg.file_name)
    out = {"status": "encrypted", "plaintext": "overwritten and removed" if done == "removed" else
           "overwritten, a name still there" if done == "overwritten" else "still there, listed in Storage"}
    if not recorded:
        out["record"] = "not written"
    return out


def plaintext_parts(main: Path) -> list[str]:
    """The at-rest names of the part files in the corpus folder whose header is plaintext (one listing, the first bytes of
    each; no driver opens anything). For the status: beside an encrypted shared file each is pending. Never raises."""
    import os

    from src.database import segment_open

    out: list[str] = []
    try:
        names = sorted(os.listdir(segment_open.corpus_folder()))
    except OSError:
        return out
    for n in names:
        m = segment_open.SEGMENT_NAME_RE.match(n)
        if m is None:
            continue
        try:
            path = segment_open.corpus_folder() / n
            ident = segment_open._identity_of_name(path)
            header = segment_open._header_of(path, ident) if ident is not None else None
            plain = header is not None and segment_open._header_encrypted(header) is not True
        except Exception:  # noqa: BLE001 - unread: not said to be plaintext here; the encrypt's own checks read it
            plain = False
        if plain:
            out.append(store_name(int(n.split(".")[0].split("-")[1])))
    return out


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
        return _done_of(parts, pending), pending
    except Exception as exc:  # noqa: BLE001 - tried again at the next unlock or by the encrypt button
        log_failure(_LOG, "the library's parts could not be encrypted yet; they stay pending", exc, key, level=logging.WARNING)
        return [], plaintext_parts(main)


def _done_of(parts: list[Part], pending: list[str]) -> list[str]:
    return [store_name(p.seg.seg_no) for p in parts if store_name(p.seg.seg_no) not in pending]
