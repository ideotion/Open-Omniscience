"""
Two-phase secure wipe — crypto-erase (instant) + optional full free-space scrub.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The panic-wipe feature exists for a journalist who must destroy a corpus *now* in
the face of an imminent seizure. The old implementation overwrote only the first
4 MiB of every file before unlinking, so most of a multi-GB corpus survived,
forensically recoverable (audit OO-02). This module replaces that with two honest
phases:

  1. ``quick_crypto_erase`` — the surgical quick pass. The store is SQLCipher
     encrypted by default and its key is derived from a random 16-byte salt kept
     in the first database page. Without a copy of that page the key can not be
     re-derived, even with the passphrase, and the ciphertext body (however many
     GB) is noise without touching it. Instant at any size, safe if interrupted. It also
     destroys the on-disk signing keys, ``anchors.db`` (encrypted or plaintext,
     matching the corpus since audit finding L1, 2026-07-17 -- either way a full
     overwrite destroys it), clears the in-memory passphrase, and removes the
     data dir.

  2. ``full_secure_erase`` — the free-space overwrite, offered after it. Rows 1579
     and 1627: against someone who has the disk AND the passphrase the first phase
     is not enough, because freed blocks can hold earlier copies of that first page
     (the log SQLite emptied, src/database/log_scrub.py), and the ciphertext body is
     still there. This fills the volume's free space with random data (chunked,
     ``passes`` times; three are recommended, one was measured not to be enough).
     On SSD/flash/copy-on-write filesystems wear-levelling can retain blocks.

Both refuse to run without an explicit ``confirm``. Neither implies physical
erasure it cannot deliver: what holds is that nothing opens without the passphrase.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import functools
import itertools
import logging
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

from src.monitoring.secret_scrub import log_failure
from src.utils.interrupts import kept

_LOG = logging.getLogger(__name__)

# SQLCipher default scheme: the 16-byte random salt lives in the first page. The
# app applies no ``cipher_plaintext_header_size`` override (src/database/connect.py),
# so overwriting page 1 destroys the salt -> the PBKDF2 key is underivable forever.
_SQLCIPHER_PAGE1 = 4096

# Bound RAM/time for both the chunked full overwrite and the free-space scrub.
_CHUNK = 8 * 1024 * 1024

# The full-overwrite pass count is user-chosen from this set (Single/Triple/Octuple).
_ALLOWED_PASSES = (1, 3, 8)

# File names under the data dir (all resolved through the real resolvers for the
# default store; derived from the base dir when an explicit dir is passed).
_MAIN_DB = "open_omniscience.db"
_CUSTODY_DB = "custody_log.db"
_ANCHORS_DB = "anchors.db"
# The cache, the sidecar that holds the salt its key is stretched with (``columnar._KDF_SIDECAR_SUFFIX``), the log the engine
# leaves beside the cache after an unclean end (ciphertext under the same key, so with the sidecar gone it is noise, but it is
# the store's own file) and the gate's probe.
_DUCK_FILES = ("analytics.duckdb", "analytics.duckdb.kdf", "analytics.duckdb.wal", ".oo_columnar_probe.duckdb")
_KEY_FILES = ("custody_ed25519.pem", "custody_ml_dsa_65.key")

# Row 1579: what holds after the erase of an encrypted library, measured. A locale key: the page shows it translated, whole.
_LIMIT_NOTE = (
    "The first page of each encrypted database, which its key is made with, was overwritten: without the passphrase, nothing in "
    "the erased library can be read. Someone who has both this disk and the passphrase may still read it from freed disk space, "
    "unless that space is overwritten or the disk discards freed blocks. An overwrite cannot reach what an SSD, a copy-on-write "
    "file system or a snapshot keeps elsewhere. This was measured on Linux only, not on Windows, macOS or a real SSD."
)
# Row 1627: the note of a free-space overwrite that ran after the erase of an encrypted library. A locale key too.
_SCRUB_NOTE = (
    "An overwrite leaves some free space unwritten, and it cannot reach what an SSD, a copy-on-write file system or a snapshot "
    "keeps elsewhere. In tests on Linux, one pass left data that could be read with the passphrase; three passes often left none, "
    "but not always."
)


# R792: the note when another program had, or may have had, the database open -- the clean guarantee above is not claimed.
_LIMIT_NOTE_NOT_CLEAN = (
    "The salt was destroyed in every file this erase reached, but another program that had the database open may have "
    "written it back into files it still held; if so, the encrypted corpus may still be recoverable with the passphrase. "
    "A byte-overwrite pass does NOT guarantee unrecoverability on SSD/flash or copy-on-write "
    "filesystems (wear-levelling / snapshots may retain old blocks)."
)


# R798: the note when a walk could not list a folder it was to erase -- the files in it were never checked.
_UNLISTED_SENTENCE = (
    "The erase could not list some of the folders it was to erase, so it could not check the files in them: the erase may be "
    "incomplete."
)
#: Row 1326: a folder or file mounted inside the data folder from another place, which the erase leaves alone.
_MOUNTS_LEFT_SENTENCE = (
    "Folders or files mounted inside the data folder from another place were not removed, and only files known by the app's own names "
    "were erased in them: the erase of the data folder is not complete (count: {n})."
)
#: Row 1623: said with the folder each is in, for a copy that ``migrate-countries`` kept and this erase did not remove.
_MIGRATION_COPY_SENTENCE = (
    "The command migrate-countries made a whole copy of your library, and this erase did not remove it. Delete it yourself. It is in:"
)
_LIMIT_NOTE_UNLISTED = (
    _UNLISTED_SENTENCE + " A byte-overwrite pass does NOT guarantee unrecoverability on "
    "SSD/flash or copy-on-write filesystems (wear-levelling / snapshots may retain old blocks)."
)


# R802 (5): the note when the data folder the erase removed is there again when the erase ends -- something wrote into it after.
_FOLDER_BACK_SENTENCE = (
    "The data folder existed again when the erase ended, although the erase had removed it: something recreated it afterwards, "
    "so the erase may be incomplete."
)
_NOT_REMOVED_SENTENCE = (
    "The data folder itself could not be removed, so something may be left in it: check it and remove it by hand."
)
# R809: the marked data drive was not there (or a different drive was at its path) when the erase ran: nothing on it was touched.
_DRIVE_ABSENT_SENTENCE = (
    "The data drive was not present. Nothing on it was checked or erased. The data on that drive still exists."
)
# R812 (a): a folder is at the drive's path, but whether it is the marked drive cannot be told (its marker file is there and cannot
# be read, or the check failed), or its identity changed before the erase wrote on it: nothing on it was touched either.
_DRIVE_UNIDENTIFIED_SENTENCE = (
    "The data drive could not be identified. Nothing on it was checked or erased. The data on that drive still exists."
)
# R809 / R797 / R798: the data drive went away while the erase ran.
_DRIVE_LOST_SENTENCE = (
    "The data drive disconnected during the erase: it was only partially erased, and what was left on it could not be checked."
)
# R812 (b): said after the sentence above only when the erase had already made the app forget the drive's id (never restored).
_DRIVE_FORGOTTEN_SENTENCE = (
    "Data on that drive may partly still exist. The app no longer remembers this drive, so it will not recognise or erase it on a "
    "later launch unless it is set up again."
)


# R812 (coordinator decision 1): the connections on that drive are kept open, never closed (a close deletes the log files BY PATH,
# on whatever drive is there now), so the key they were opened with stays in memory: the cost, said, and never "destroyed".
_DRIVE_KEY_IN_MEMORY_SENTENCE = (
    "The key to the data on that drive stays in this app's memory until the app is closed: close the app now."
)


def _drive_failure_sentence(report: dict) -> str:
    """R809 / R812: the sentence for an erase that did not reach the drive, or that the drive left; "" for neither."""
    key = (" " + _DRIVE_KEY_IN_MEMORY_SENTENCE) if report.get("drive_key_in_memory") else ""
    if report.get("drive_absent"):
        return (_DRIVE_UNIDENTIFIED_SENTENCE if report.get("drive_unidentified") else _DRIVE_ABSENT_SENTENCE) + key
    if report.get("drive_lost"):
        return _DRIVE_LOST_SENTENCE + (" " + _DRIVE_FORGOTTEN_SENTENCE if report.get("drive_forgotten") else "") + key
    return ""
_KEYS_LEFT_SENTENCE = (
    "Some of the app's own key files could not be removed from the keys folder, so the erase may be incomplete: remove them by hand."
)
#: R828 (2): the app's at-rest record could not be overwritten and removed; never said as destroyed.
_RECORD_LEFT_SENTENCE = (
    "The app's at-rest record could not be overwritten and removed, so key material may remain on the disk: the erase may be "
    "incomplete."
)
#: R823: database copies without evidence, rewritten in full (said apart, never in "Wiped n/n"), and those a stop or a failure left.
_COPIES_OVERWRITTEN_SENTENCE = "Database copies that could not be shown to be encrypted were overwritten in full rather than crypto-erased (count: {n})."
_COPIES_SHORT_SENTENCE = "Database copies that could not be shown to be encrypted were only partially overwritten, or not at all, so the erase may be incomplete (count: {n})."
#: R826: the split corpus's segments without evidence, rewritten in full; and those left short of that (a stop, a failure, a segment
#: name with another name or a link at it, a folder that could not be read).
_SEGMENTS_OVERWRITTEN_SENTENCE = "Corpus files that could not be shown to be encrypted were overwritten in full instead of being crypto-erased (count: {n})."
#: Row 378 (R836 Q2): what is left in the shaped folders may be the operator's, or the app's own under a name an older version
#: gave it, so the erase of the data folder is never said to be complete: the folders by their (the app's) names, a count only.
_SHAPED_LEFT_SENTENCE = (
    "Items were left in the app's {folders} folders, because the app did not create them or wrote them under an older name: "
    "the erase of the data folder is not complete (count: {n})."
)
#: Row 378 (coordinator's ruling amending R837): a Hugging Face sign-in token file the erase saw and left, or could not overwrite
#: and remove. The token is a credential of the operator's Hugging Face account, which only they can revoke.
_HF_TOKEN_LEFT_SENTENCE = (
    "A Hugging Face sign-in token may remain in {folders}: you can revoke it in your Hugging Face account."
)
#: R839 / R840 (row 438): files that also had another name elsewhere on the disk (a hard link), counts only, never a name.
_LINKED_WRITTEN_SENTENCE = (
    "Some of the app's own files also had another name elsewhere on the disk; they were overwritten all the same, so that other "
    "name now leads to overwritten data (count: {n})."
)
_LINKED_LEFT_SENTENCE = (
    "Some files also had another name elsewhere on the disk, so they were not overwritten, only removed from here: their contents "
    "may remain under that other name, and the erase is not complete (count: {n})."
)
_LINKED_KEYS_SENTENCE = (
    "Some key files also had another name elsewhere on the disk and could not be shown to be this installation's own, so they "
    "were not overwritten, only removed from here: their contents may still be readable through that other name, and the erase "
    "is not complete (count: {n})."
)
_LINKED_REFUSED_SENTENCE = (
    "Some copies that may hold articles and the salt of their key were left, because they also had another name elsewhere on the "
    "disk and could not be shown to be the app's own: the erase is not complete (count: {n})."
)
# R797 (c), row 332: a whole rewrite stopped short (to keep the disk reserve, or on an error): "partially overwritten", never destroyed.
_PARTIAL_SENTENCE = (
    "Some files were only partially overwritten (the rewrite stopped to keep free disk space, or on an error) before they were "
    "deleted: the erase may be incomplete."
)
# Row 332, Revision 3: a file the erase could not overwrite (a read-only key file, a salt page whose write failed), other than a
# partial rewrite and a file in a folder it could not check (each said under its own reason).
_FAILED_SENTENCE = "Some files could not be overwritten before they were deleted: the erase may be incomplete."


def _incomplete_sentences(report: dict) -> str:
    """R797 (c) and Revision 3 (row 332): the two sentences, each followed by a space, for the counts the report carries."""
    return ((_PARTIAL_SENTENCE + " " if report.get("partially_overwritten") else "")
            + (_FAILED_SENTENCE + " " if report.get("not_overwritten") else ""))


_SEGMENTS_SHORT_SENTENCE = "Some corpus files could not be overwritten, or only partially, so the erase may be incomplete (count: {n})."
_DEFENCE_TAIL = (
    " A byte-overwrite pass does NOT guarantee unrecoverability on "
    "SSD/flash or copy-on-write filesystems (wear-levelling / snapshots may retain old blocks)."
)
# R815 (3): the clean guarantee (_LIMIT_NOTE) only for a main database positively known to be encrypted. Plaintext fails closed to
# the first sentence, a main database whose state could not be read to the second (R817 notes 7 and 7u): no key was destroyed.
_PLAINTEXT_SENTENCE = (
    "The main database was not encrypted, so no key was destroyed: old pages of it may remain on the disk after the overwrite "
    "and delete. Full-disk encryption is the remedy."
)
_UNKNOWN_SENTENCE = (
    "The main database could not be confirmed as encrypted, so this erase cannot promise it is unreadable: old pages of it may "
    "remain on the disk after the overwrite and delete. Full-disk encryption is the remedy."
)


def _plain_sentence(encrypted: bool | None) -> str:
    """R815 (3): the fail-closed sentence for a main database not known to be encrypted (plaintext, or unknown)."""
    return _PLAINTEXT_SENTENCE if encrypted is False else _UNKNOWN_SENTENCE


_NOT_CLEAN_PLAIN_SENTENCE = (
    "Another program that had the database open may have written to files it still held, so the erase may be incomplete."
)


#: R815 / R817 (2): what is said of the plaintext main database (in the data folder or outside it), apart from "Wiped n/n"; the
#: same words, translated, in the panic page. ``first_page`` is the fallback where an open file cannot be unlinked (R817 (4)).
PLAIN_STORE_STATE = {
    "overwritten": "The unencrypted main database was overwritten in full.",
    "partially_overwritten": "The unencrypted main database was only partially overwritten.",
    "not_overwritten": "The unencrypted main database was not overwritten.",
    "first_page": "The unencrypted main database had its first page overwritten.",
}
#: R819 (4) / R820 (6): the same four states for a main database whose encryption could not be determined (it was handled as if
#: unencrypted, so never "unencrypted" in words).
PLAIN_STORE_STATE_UNKNOWN = {
    "overwritten": "The main database was overwritten in full.",
    "partially_overwritten": "The main database was only partially overwritten.",
    "not_overwritten": "The main database was not overwritten.",
    "first_page": "The main database had its first page overwritten.",
}
#: R819 (4): what the erase found the main database to be, said on the CLI and in the HTTP answer (``corpus_encryption``).
CORPUS_ENCRYPTION = {
    "encrypted": "The main database was encrypted, and its key data was overwritten.",
    "encrypted_key_left": "The main database was encrypted, but its first page could not be overwritten, so its key may still be "
                          "on the disk.",
    "not_encrypted": "The main database was not encrypted.",
    "unknown": "Whether the main database was encrypted could not be determined.",
}
PLAIN_STORE_REASON = {
    "absent": "It was no longer there.",
    "unidentified": "It could not be identified, so nothing there was touched.",
    "changed": "Another file was at its place, so nothing there was touched.",
    "drive": "The data drive changed or went away during the erase, so it was not rewritten.",
    "reserve": "The overwrite stopped to leave free space on a nearly full disk.",
    "write_failed": "A write to it failed.",
    "stopped": "The overwrite was stopped before it finished.",
    "pool": "The app's own connection to it could not be confirmed closed.",
}
#: R818 (b): after "had its first page overwritten", always (row 610: the first-page fallback on Windows never rewrites the rest either).
PLAIN_STORE_REST = "The rest was not overwritten."
#: R818 (a): information only, as the body rewrite starts (the CLI prints it; the page shows it before the request).
PLAIN_STORE_NOTICE = ("Overwriting the unencrypted main database may take several minutes. Closing this page does not stop it; "
                      "quitting the app does, and by then the file is already deleted.")
#: R819 (4): the same notice for a main database whose encryption could not be determined.
#: CLI only (the page cannot know before the erase), so it names the command, never "this page" (Plan, row 396).
PLAIN_STORE_NOTICE_UNKNOWN = ("Overwriting the main database may take several minutes. Stopping this command stops it; the file is "
                              "already deleted.")
#: The notice for the body rewrite that is starting now (set just before :data:`plain_rewrite_notice` is called).
plain_notice_now: str = PLAIN_STORE_NOTICE
#: R818 (c): for the overwritten state.
PLAIN_STORE_OTHER_NAMES_OVERWRITTEN = ("Other names for it remain on the disk and now lead to the overwritten content, so a copy "
                                       "kept under another name is no longer usable (count: {n}).")
#: R818 (c), Plan: for the partially overwritten state (parts of the old content may remain under those names).
PLAIN_STORE_OTHER_NAMES_PARTIAL = ("Other names for it remain on the disk and now lead to partly overwritten content; parts of the old "
                                   "content may still be readable through them (count: {n}).")
PLAIN_STORE_DELETED = "It was deleted."
PLAIN_STORE_NOT_DELETED = "It could not be deleted: remove it by hand."
PLAIN_STORE_OTHER_NAMES = "Other names for it remain on the disk and lead to the same file (count: {n})."


#: Row 1610: each store kept apart from the library (the custody log, a lane) that was not encrypted, or not shown to be: one line per
#: store, its file name first, on the command line and (translated) on the page.
SEPARATE_STORE_FORM = {"plain": "{store}: this database was not encrypted.",
                       "unknown": "{store}: this database could not be confirmed as encrypted."}
SEPARATE_STORE_STATE = {
    "overwritten": "It was overwritten in full.",
    "partially_overwritten": "It was only partially overwritten.",
    "not_overwritten": "It was not overwritten.",
    "first_page": "Its first page was overwritten.",
}
SEPARATE_STORES_REST = ("Old pages of these databases may remain on the disk after the overwrite and delete. Full-disk encryption is the "
                        "remedy.")
#: Said by the command line as their overwrite starts (the page says its own words while the answer is awaited).
SEPARATE_STORES_NOTICE = ("Overwriting the databases kept apart from the library that were not encrypted may take several minutes. "
                          "Stopping this command stops it.")
#: In the report's limit, whatever became of them (each one's own line says that), so the closing guarantee is not said either.
_SEPARATE_STORES_SENTENCE = ("Databases kept apart from the library were not shown to be encrypted, so destroying a key does not protect "
                             "them (count: {n}): old pages of them may remain on the disk. Full-disk encryption is the remedy.")


def separate_store_sentences(report: dict) -> list[str]:
    """Row 1610: one line per store of ``report["separate_stores"]``, then the remedy (none when there is no such store)."""
    out = []
    for st in report.get("separate_stores") or []:
        words = [SEPARATE_STORE_FORM["plain" if st.get("form") == "plain" else "unknown"].format(store=st.get("store")),
                 SEPARATE_STORE_STATE.get(str(st.get("state")), SEPARATE_STORE_STATE["not_overwritten"])]
        if st.get("state") == "first_page":
            words.append(PLAIN_STORE_REST)
        if st.get("reason") in PLAIN_STORE_REASON:
            words.append(PLAIN_STORE_REASON[st["reason"]])
        if st.get("touched"):
            words.append(PLAIN_STORE_DELETED if st.get("deleted") else PLAIN_STORE_NOT_DELETED)
        if st.get("other_names"):
            line = {"overwritten": PLAIN_STORE_OTHER_NAMES_OVERWRITTEN,
                    "partially_overwritten": PLAIN_STORE_OTHER_NAMES_PARTIAL}.get(str(st.get("state")), PLAIN_STORE_OTHER_NAMES)
            words.append(line.format(n=int(st["other_names"])))
        out.append(" ".join(words))
    return [*out, SEPARATE_STORES_REST] if out else []


def plaintext_store_sentences(report: dict) -> list[str]:
    """R815 (2)/(4): the plain words for ``report["plaintext_store"]`` (none when there is no such store)."""
    st = report.get("plaintext_store")
    if not isinstance(st, dict) or st.get("state") not in PLAIN_STORE_STATE:
        return []
    out = [(PLAIN_STORE_STATE_UNKNOWN if st.get("form") == "unknown" else PLAIN_STORE_STATE)[st["state"]]]
    if st["state"] == "first_page":
        out.append(PLAIN_STORE_REST)  # row 610: always, the Windows first-page fallback (R817 (4)) included, which has no reason
    if st.get("reason") in PLAIN_STORE_REASON:
        out.append(PLAIN_STORE_REASON[st["reason"]])
    if st.get("touched"):
        out.append(PLAIN_STORE_DELETED if st.get("deleted") else PLAIN_STORE_NOT_DELETED)
    if st.get("other_names"):
        line = {"overwritten": PLAIN_STORE_OTHER_NAMES_OVERWRITTEN,
                "partially_overwritten": PLAIN_STORE_OTHER_NAMES_PARTIAL}.get(st["state"], PLAIN_STORE_OTHER_NAMES)
        out.append(line.format(n=int(st["other_names"])))
    return out


#: R815 (3): what the last erase in this process found the main database to be (None: none ran, or it could not tell); the
#: free-space scrub that follows it claims the crypto-erase guarantee only when this is True.
_LAST_ERASE_ENCRYPTED: bool | None = None
#: Row 1610: whether that erase also met a separate store not shown to be encrypted: the scrub then never claims the guarantee.
_LAST_ERASE_SEPARATE = False


def _guarantee_state(report: dict) -> bool | None:
    """R820 (6): ``encrypted_corpus`` as far as the guarantee may lean on it: an encrypted main database whose first page could not
    be overwritten (``encrypted_key_left``) keeps its key on the disk, so the encrypted sentence is never said for it (None: the unknown sentence)."""
    if report.get("corpus_encryption") == "encrypted_key_left":
        return None
    return report.get("encrypted_corpus")


def _clean_note(encrypted: bool | None) -> str:
    """R815 (3): the note of a clean erase; the crypto-erase guarantee only when the main database is known to be encrypted."""
    return _LIMIT_NOTE if encrypted is True else _plain_sentence(encrypted) + _DEFENCE_TAIL


def _open_names_stay() -> bool:
    """Row 590: this platform refuses to unlink a file some handle holds open (Windows: SQLite and ``os.open`` open without share-
    delete)."""
    return os.name == "nt"


#: Row 590 (Windows): per erase (its hold generation), what it meant to remove: retried by :func:`retry_names_left`.
_RETRY_NAMES: dict[int, dict] = {}


def _born_ns(st: os.stat_result) -> int | None:
    """Row 590: when the entry was created, where the platform gives a time that no write or close changes: ``st_birthtime_ns``,
    and on Windows ``st_ctime_ns`` without it (the creation time there; elsewhere the last change of the inode, never used).
    Never the size or the modification time: closing a database handle can change both."""
    born = getattr(st, "st_birthtime_ns", None)
    if born is None and os.name == "nt":
        born = getattr(st, "st_ctime_ns", None)
    return born


def _retry_ident(path: Path) -> tuple[int, int, int | None] | None:
    """Row 590: the (device, file id, creation time) at ``path`` itself, a link never followed; None when it cannot be looked at.
    The creation time is there because a file system whose ids come from the directory slot (FAT, exFAT) gives a new file in a
    freed slot the id of the one that was there."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, _born_ns(st))


def _dir_ident(path: Path) -> tuple[int, int, int | None] | None:
    """Row 590: a plain folder's (device, file id, creation time), read without following a link; None for anything else or when
    unreadable."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    # a file system without stable file ids (0) cannot tell two folders apart: no identity, so no retry
    return (st.st_dev, st.st_ino, _born_ns(st)) if st.st_ino and stat.S_ISDIR(st.st_mode) and _kind(path) == "dir" else None


#: Row 590: the most entries one erase records for the retry; with more left behind than this, nothing is recorded or retried.
_RETRY_MAX = 4096


def _retry_entry(base: Path, *, whole: bool, names: list[str]) -> dict | None:
    """Row 590: what :func:`retry_names_left` may remove later, read when the erase returns: the data folder's identity, and under
    each of ``names`` that is in it now every entry by its place and its own (device, file id, creation time), a link as itself and
    never followed. Read at that moment, after the erase's own removal: an entry that arrived between that removal and this reading
    is recorded with the rest. Left out, so never removed later: an entry that cannot be looked at, one with no file id, one on another device, a mount point
    with whatever is in it (row 1326), and whatever is in a folder that cannot be listed. None (nothing is retried) when the folder has no identity or too much was left."""
    ident = _dir_ident(base)
    if ident is None:
        return None
    wanted = set(names)
    mounts = _mounts_below(base)
    tree: list[tuple[tuple[str, ...], bool, tuple[int, int, int | None]]] = []  # a folder before what it holds
    todo: list[tuple[str, ...]] = [(e.name,) for e in sorted(_listing(base, None), key=lambda e: e.name, reverse=True) if e.name in wanted]
    top = [parts[0] for parts in reversed(todo)]
    while todo:
        parts = todo.pop()
        here = base.joinpath(*parts)
        kind, fid = _kind(here), _retry_ident(here)
        if kind in ("absent", "unreached") or fid is None or not fid[1] or fid[0] != ident[0] or here in mounts:
            continue
        if len(tree) >= _RETRY_MAX:
            return None
        tree.append((parts, kind == "dir", fid))
        if kind == "dir":
            todo.extend((*parts, e.name) for e in sorted(_listing(here, None), key=lambda e: e.name, reverse=True))
    return {"base": str(base), "ident": ident, "whole": whole, "names": top, "tree": tree} if whole or tree else None


def retry_names_left(generation: int | None, *, last: bool = False) -> int:
    """Row 590: on Windows a name the app's own pool or the erase's kept descriptors held could not be unlinked (no open file is
    removed there), so a destroyed store kept its name and the next start showed a lock screen for it. Once those are closed (after
    the pool's disposal, or after the late pass when it has descriptors to let go: once, never both), the removal the erase made is made again, of what
    it recorded only (:func:`_retry_entry`): a name goes only while it is still the entry recorded at it (device, file id and
    creation time; as row 602 removes a store's name), one whose creation time was recorded and cannot be read now stays, a link
    goes as itself and is never followed; a folder only once empty, and the data folder itself only when
    the erase was to remove it whole. Whatever arrived since the record was read stays, with the folders that hold it. Nothing when the drive was
    absent, lost or changed (no entry is recorded then) or the path no longer holds that same plain folder. What stays: the instant
    between each check and its removal, which no portable call closes. The report keeps what was measured when the erase returned;
    this logs a count of the recorded names that are gone, never a name (R734/R736). One retry only: the entry is forgotten by
    the call, whatever it removed, so a name still held then stays and no later call acts on an old record (``last`` is kept for
    the callers and changes nothing). Never raises."""
    if generation is None:
        return 0
    rescrub_linked(generation, close=True)
    entry = _RETRY_NAMES.pop(generation, None)
    if not _open_names_stay() or not entry:
        return 0
    try:
        base = Path(entry["base"])
        ident = tuple(entry["ident"])
        if _dir_ident(base) != ident:
            return 0  # gone, a link now, or another folder (or drive) at that path: nothing is removed
        there = [n for n in entry["names"] if _kind(base / n) != "absent"]
        same: set[tuple[str, ...]] = {()}  # the recorded folders that are still themselves, each reached through such folders only
        for parts, is_dir, fid in entry["tree"]:
            here = base.joinpath(*parts)
            if parts[:-1] not in same:
                continue  # under a folder that is another one now, or a link: never entered
            if is_dir:
                if _dir_ident(here) == tuple(fid):
                    same.add(parts)
            elif _kind(here) in ("file", "link", "other") and _retry_ident(here) == tuple(fid):
                with contextlib.suppress(OSError):
                    os.unlink(here)  # this name only: a link is removed, never followed
        for parts, is_dir, fid in reversed(entry["tree"]):
            if is_dir and parts in same and _dir_ident(base.joinpath(*parts)) == tuple(fid):
                with contextlib.suppress(OSError):
                    os.rmdir(base.joinpath(*parts))  # only an empty folder goes
        if entry["whole"] and _dir_ident(base) == ident:
            with contextlib.suppress(OSError):
                os.rmdir(base)
        gone = sum(_kind(base / n) == "absent" for n in there)
        if gone:
            _LOG.warning("crypto-erase: %d name(s) the app's own handles had kept were removed once they were closed", gone)
        return gone
    except Exception:  # noqa: BLE001 - the erase is done; this is tidying
        return 0


def settle_removed(report: dict) -> bool:
    """R802 (5): measure ``removed`` again, AFTER the erase's last log line, and say so truthfully. A data folder the erase removed whole
    that is there again makes ``removed`` False, sets ``folder_back`` and puts the "may be incomplete" sentence first in ``limit``.
    Logs nothing (a log line after the measure is what this measure is for). Returns ``removed``. Never raises."""
    try:
        if report.get("drive_absent") or report.get("drive_lost"):
            report["removed"] = False  # R809: a drive that was not there, or went away, is never measured as "removed"
            return False
        if report.get("scope") != "data-folder" or not report.get("data_dir"):
            return bool(report.get("removed"))
        if report.get("folder_kept_foreign"):
            # R806: a folder kept on purpose for its keys is said as kept, never as "could not be removed"; anything else at its top
            # now (a removal that failed, or something written there after) is said as not removed, so "kept" never hides it.
            base = Path(report["data_dir"])
            if not _present(base):
                report["folder_kept_foreign"] = False  # gone since (the operator removed it): nothing is kept any more
                report["removed"] = True
                return True
            seg = report.get("corpus_segments") or {}
            corpus_kept = bool(seg.get("foreign") or seg.get("left")) and _kind(base / CORPUS_DIR) != "absent"
            # row 378: a shaped folder kept for what it holds, still there (one removed since is kept for nothing)
            shaped = {f: int(n or 0) for f, n in (report.get("shaped_left") or {}).items() if _kind(base / f) == "dir"}
            report["shaped_left"] = shaped  # one removed since is no longer said to be left
            if _kind(base / "keys") == "absent":
                # its keys folder is gone since: nothing is kept for it any more (security reads, row 402: never a stale count)
                report["folder_kept_foreign"] = corpus_kept or bool(shaped)
                # the count the erase gave: items not the app's AND segments it left (Opus read, row 402)
                report["kept_items"] = (int(seg.get("foreign") or 0) + int(seg.get("left") or 0) if corpus_kept else 0) + sum(shaped.values())
                report["keys_left"] = 0
                report["keys_left_names"] = []
            failed: list[OSError] = []
            # R826: the corpus folder is kept on purpose when it holds items that are not the app's, as keys is (R806)
            rest = sorted(e.name for e in _listing(base, failed.append) if e.name != "keys"
                          and not (corpus_kept and e.name == CORPUS_DIR) and e.name not in shaped)
            if failed:
                rest = rest or ["?"]  # could not be listed: never read as "only keys is left"
            if rest:
                report["not_removed"] = sorted({*(report.get("not_removed") or []), *rest})
                limit = report.get("limit")
                if not isinstance(limit, str):
                    report["limit"] = _NOT_REMOVED_SENTENCE + _DEFENCE_TAIL
                elif _NOT_REMOVED_SENTENCE not in limit:  # row 622 (security read): said once, wherever the erase already put it
                    report["limit"] = _NOT_REMOVED_SENTENCE + " " + limit
            report["removed"] = False
            return False
        removed_before = bool(report.get("removed")) or bool(report.get("removed_at_rmtree"))
        removed = not _present(Path(report["data_dir"])) and not report.get("folder_moved")
        report["removed"] = removed
        if not removed and not removed_before:
            # The erase never removed it (a link as the data folder, an entry it could not delete): said as that, never "came back".
            limit = report.get("limit")
            if not isinstance(limit, str) or limit == _LIMIT_NOTE:
                report["limit"] = _NOT_REMOVED_SENTENCE + _DEFENCE_TAIL
            elif _NOT_REMOVED_SENTENCE not in limit:  # row 622 (security read): said once, wherever the erase already put it
                report["limit"] = _NOT_REMOVED_SENTENCE + " " + limit
        elif not removed:
            report["folder_back"] = True
            limit = report.get("limit")
            if not isinstance(limit, str) or limit == _LIMIT_NOTE:
                report["limit"] = _FOLDER_BACK_SENTENCE + _DEFENCE_TAIL
            elif _FOLDER_BACK_SENTENCE not in limit:
                report["limit"] = _FOLDER_BACK_SENTENCE + " " + limit
        return removed
    except Exception:  # noqa: BLE001 - an erase result is never lost to its own bookkeeping
        report["removed"] = False
        return False


def _latch(base: Path) -> None:
    """R802 (2): from here to the end of the process nothing in the app writes into ``base`` or makes it again (``src.paths.latch_erased``),
    set while the error journal's lock is held so a record being written lets its file and lock file go first."""
    try:
        from src.monitoring.errorlog import latch_for_erase

        latch_for_erase(base)
    except Exception:  # noqa: BLE001 - the latch is set whatever the journal could do
        from src.paths import latch_erased

        latch_erased(base)


#: Row 1627: where the library file an erase is about to remove really is (a ``DATABASE_URL`` file or a linked one may be on another drive than
#: the data folder): its real path and its device.
_LIBRARY_PLACE: tuple[str, int] | None = None


def _note_library_place(main: Path) -> None:
    global _LIBRARY_PLACE
    with contextlib.suppress(OSError):  # not there (a second erase): the first one's answer stays
        _LIBRARY_PLACE = (os.path.realpath(main), os.stat(main).st_dev)


def _latch_outside(paths: dict, base: Path) -> None:
    """R802: the stores an override put outside ``base`` (``DATABASE_URL``'s main file, ``OO_COLUMNAR_DIR``'s columnar files), each
    latched by its exact file and side files, so nothing in this process makes them again; their folder is never latched whole."""
    try:
        from src.paths import erased_folder_of, latch_erased

        files: list[Path] = []
        main = paths.get("main_db")
        if isinstance(main, Path):
            _note_library_place(main)
            files += [main, *(Path(str(main) + s) for s in ("-wal", "-shm", "-journal"))]
        store = paths.get("store_dir")
        if isinstance(store, Path):
            files += [store / n for n in _DUCK_FILES]
        for f in files:
            if not erased_folder_of(f):
                latch_erased(f)
    except Exception:  # noqa: BLE001 - never blocks the erase; the folder's own latch is already set
        _LOG.warning("CRYPTO-ERASE: could not latch a store outside the data folder")


#: The data folder of the erase running in this context, so the log lines of the helpers it calls are masked against it too.
_ERASE_ROOT: contextvars.ContextVar[Path | None] = contextvars.ContextVar("_ERASE_ROOT", default=None)
#: R839 (row 438): the files with a second name this erase met, each once by ``(device, inode)``: ``keyed`` were overwritten
#: regardless (key material, salt pages, the corpus), ``left`` were not written, only their name removed, ``refused`` (R840) may be the
#: app's own corpus data (a segment, a database copy, a log of the plaintext store) not positively known, so neither written nor
#: removed. ``None`` outside an erase.
_LINK_NOTES: contextvars.ContextVar[dict[str, set] | None] = contextvars.ContextVar("_LINK_NOTES", default=None)


def _note_link(st: os.stat_result | None, *, keyed: bool = False, refused: bool = False, key: bool = False) -> None:
    """R839 / R840 / R841: a regular file with more than one name, read through the kept handle (``fstat``), noted for the report:
    ``key`` a key file not verified to be this installation's own (never written, its name here removed)."""
    notes = _LINK_NOTES.get()
    if notes is not None and st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink != 1:
        notes["key" if key else "refused" if refused else "keyed" if keyed else "left"].add((st.st_dev, st.st_ino))


#: Row 332 (R797 (c)): each whole rewrite of this erase that stopped short (the disk reserve, an error), as (path, bytes written,
#: bytes it was to write); set by :func:`_quick_crypto_erase` for the length of one erase, None elsewhere.
_PARTIALS: contextvars.ContextVar[list[tuple[str, int, int, tuple[int, int] | None]] | None] = contextvars.ContextVar("_PARTIALS", default=None)


def _note_partial(path: Path | None, written: int, total: int, stop: str, ident: tuple[int, int] | None = None) -> None:
    """R797 (c): a whole rewrite that stopped short is "partially overwritten" (bytes done of bytes known), logged with the path as
    its role (R734/R736), never "destroyed"; noted for the report when an erase is collecting."""
    _LOG.warning("crypto-erase: partially overwritten %s (%d of %d bytes; stopped: %s)",
                 _masked([str(path)])[0] if path is not None else "a held file", written, total, stop)
    partials = _PARTIALS.get()
    if partials is not None and path is not None:
        partials.append((str(path), written, total, ident))


def _clear_partial(path: Path, ident: tuple[int, int] | None) -> None:
    """A file an earlier pass rewrote only in part and a later pass rewrote in full is no longer "partially overwritten": the
    same file by identity, never another one put at its name since (delta security read A, row 332)."""
    partials = _PARTIALS.get()
    if partials and ident is not None:
        key = str(path)
        partials[:] = [e for e in partials if not (e[0] == key and e[3] == ident)]


def _link_counts(notes: dict[str, set]) -> dict[str, int]:
    """The report's counts (R839/R840), each file once: one overwritten in any pass is never also said as left or refused."""
    keyed = notes["keyed"]
    refused = notes["refused"] - keyed
    key = notes.get("key", set()) - keyed
    return {"written": len(keyed), "left": len(notes["left"] - keyed - refused - key), "refused": len(refused), "keys": len(key)}


def _masked(paths: list[str], root: Path | None = None) -> list[str]:
    """``paths`` for a log line (R734/R736): each as its role (``<data>/.../name``, ``<home>/.../name``, ``.../name``), and the
    whole list withheld when the masking itself fails, never written as given. ``root`` is the data folder of the erase: given,
    the masking never asks ``src.paths.data_dir``, which would make again the folder the erase has just removed."""
    try:
        from src.monitoring.path_tokens import tokenise_paths

        root = root if root is not None else _ERASE_ROOT.get()
        data_root = None if root is None else str(root)
        return [tokenise_paths(p, data_root=data_root) for p in paths]
    except Exception:  # noqa: BLE001 - a log line never carries a raw path
        return ["(path withheld)"] * len(paths)


#: Row 1613: how long the erase waits for the first answer of the drive behind the ``corpus`` link, and then for its next progress.
_BEHIND_ANSWER_S = 2.0
_BEHIND_STALL_S = 10.0
_BEHIND_CHUNK = 1024 * 1024  # what counts as progress in a rewrite there


class _GivenUp(Exception):  # noqa: N818 - the erase went on without this helper
    """Row 1613: raised in a helper the erase no longer waits for, before it touches anything more. Never an ``OSError``: no step takes
    it for a file that could not be written."""


class _Behind:
    """Row 1613: what a helper working behind the ``corpus`` link and the erase waiting for it share."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.limit = _BEHIND_ANSWER_S
        self.last = time.monotonic()
        self.given_up = False


_BEHIND: contextvars.ContextVar[_Behind | None] = contextvars.ContextVar("_BEHIND", default=None)


def _moving() -> bool:
    """Row 1613: said by a helper before each thing it does behind the link: it is getting on, and still waited for. Raises
    :class:`_GivenUp` when it is not. False, and nothing done, in every other thread."""
    behind = _BEHIND.get()
    if behind is None:
        return False
    with behind.lock:
        if behind.given_up:
            raise _GivenUp
        behind.last = time.monotonic()
        behind.limit = _BEHIND_STALL_S
    return True


def _behind_link(job: Callable[[], Any]) -> tuple[bool, Any]:
    """Row 1613: ``job()``, which reads and writes behind the ``corpus`` link, on a thread of its own, and ``(True, its result)``; or
    ``(False, None)`` when the drive gave no answer within :data:`_BEHIND_ANSWER_S`, or made no progress for :data:`_BEHIND_STALL_S`
    (a rewrite that gets on is never cut), or the job failed. A call that hangs cannot be cut short from outside, so the thread is left
    behind; it does nothing more, should the drive answer later (:func:`_moving`)."""
    from src.paths import erase_owned

    behind = _Behind()
    got: list[Any] = []

    def _run() -> None:
        _BEHIND.set(behind)  # in this thread's own copy of the context
        try:
            with erase_owned():  # the erase's own writes, also where the link leads into the folder it latched (R802): per thread
                got.append(job())
        except _GivenUp:
            return
        except Exception as exc:  # noqa: BLE001 - never raises into the erase: said as not reached
            log_failure(_LOG, "could not finish behind the corpus link", exc, level=logging.WARNING)

    helper = threading.Thread(target=contextvars.copy_context().run, args=(_run,), name="erase-behind-link", daemon=True)
    try:
        behind.last = time.monotonic()
        try:
            helper.start()
        except RuntimeError:  # no thread to be had: not looked at
            return False, None
        while True:
            with behind.lock:
                wait = behind.last + behind.limit - time.monotonic()
            helper.join(max(wait, 0.0))
            if not helper.is_alive():
                return bool(got), got[0] if got else None
            with behind.lock:
                if time.monotonic() - behind.last >= behind.limit:
                    behind.given_up = True  # under the lock its helper asks under
                    return False, None
    finally:
        behind.given_up = True  # also when the wait itself was interrupted: nobody waits for the helper any more


class _NotThePinned(Exception):  # noqa: N818 - a refusal, not an error
    """Row 602 (R895): the file :func:`_overwrite` opened is not the one ``pin`` names (another file was put at its name since the
    verdict). Not an ``OSError``, so it reaches the caller, which decides what the store is said to be."""


def _overwrite(path: Path, *, keyed: bool | Callable[[os.stat_result], bool], refused: bool = False, head_bytes: int | None = None, zeros: bool = False, at: _At | None = None, unverified: str = "key", capped: bool = True, pin: tuple[int, int] | None = None) -> bool | None:
    """Overwrite ``path`` in place with random data, then fsync. When ``head_bytes``
    is given only that prefix is overwritten (the crypto-erase salt-page case);
    otherwise the whole file is overwritten in bounded chunks (small files only —
    the big encrypted corpus is handled by its header, never rewritten). Returns
    whether every byte was actually written and fsynced -- callers must NOT report
    a destructive overwrite as done just because no exception reached them; a
    silent False here with the outcome still reported as success is exactly the
    false-confidence bug audit OO-02 exists to eliminate.

    Writes ONLY a regular file at ``path`` itself: a symlink is never written through (its target may be anywhere,
    outside the data dir included) and a FIFO, socket or device is never opened to write (it would block or reach
    hardware); either is reported as not overwritten. ``O_NOFOLLOW`` where the platform has it, so a name swapped for
    a link between a check and the open is refused too; elsewhere the link check right before the open. With ``at`` (row 387),
    the name is opened in the folder the walk holds a handle on, never looked up by its path.

    R839 (row 438): a regular file with more than one name (``st_nlink`` read by ``fstat`` on the handle about to be written, at
    the moment of the decision) is written only when ``keyed`` (key material, a salt page, the corpus: the erase guarantee first),
    and noted as such; otherwise it is NOT written and ``None`` is returned (neither done nor failed: its contents may remain
    under its other name, which the report says), noted too. Every caller says which it is: there is no default.

    R797 (row 332): a whole rewrite (no ``head_bytes``) writes only the regions that hold data, never a hole, and stops before the
    drive's free space would fall under :data:`_DISK_RESERVE`; a stop is "partially overwritten" (:func:`_note_partial`) and
    returns False, never True. ``capped`` False (key files, and the logs that hold copies of the salt page, R797 (a)) is never
    held to the reserve. A salt page (``head_bytes``) is written whole, never held to it.

    Row 602 (R895): with ``pin`` (a ``(st_dev, st_ino)``), the descriptor about to be written must be that very file, by its own
    ``fstat``; anything else is closed unwritten and :class:`_NotThePinned` is raised."""
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
    linked: os.stat_result | None = None  # a file with another name about to be written: noted as written only once it is (Opus read)
    try:
        if at is not None:
            fd = os.open(at.name, flags, dir_fd=at.dfd)
        else:
            if path.is_symlink():
                raise OSError("a link is never written through")
            fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("not a regular file")
        except OSError:
            os.close(fd)
            raise
        if pin is not None and (st.st_dev, st.st_ino) != tuple(pin):
            os.close(fd)
            raise _NotThePinned  # row 602 (R895): never a byte into a file the verdict did not judge
        if st.st_nlink != 1:  # row 380 (R810 (4)): a link count that cannot be read (0) counts as more than one
            if callable(keyed):
                # R841 (row 438 / R810 (3)): a key file with another name is written only when verified, through this descriptor's
                # fstat (its identity), to be this installation's own; never on a guess
                own = _verified_on(fd, st, keyed)
                # ``unverified``: how a file the check did not clear is said: "key" (R841) or "refused" (a store's page 1 that is not
                # the pinned one: a possible copy of the corpus, R840)
                if not own:
                    _note_link(st, key=unverified == "key", refused=unverified == "refused")
                keyed = own
            elif not keyed:
                _note_link(st, refused=refused)  # ``refused``: the caller leaves its name too (R840)
            if keyed:
                linked = st
            if not keyed:
                os.close(fd)
                return None  # R839: another name holds this file; never written through this one
        if head_bytes is None:
            return _overwrite_whole(path, fd, linked=linked, refused=refused, zeros=zeros, capped=capped)
        limit = min(st.st_size, head_bytes)
        with os.fdopen(fd, "r+b", buffering=0) as f:
            written = 0
            # ``while True: if not <wanted>: break``, not ``while <wanted>:``: the back-edge of the second sits outside the ``with``'s exception table
            # on CPython 3.13 (src/utils/interrupts.py; R161/R163)
            while True:
                if written >= limit:
                    break
                n = min(_CHUNK, limit - written)
                chunk = bytes(n) if zeros else os.urandom(n)
                _moving()
                f.write(chunk)
                written += len(chunk)
            f.flush()
            os.fsync(f.fileno())
        _note_link(linked, keyed=True)  # None (one name): nothing to note
        return True
    except OSError:
        _note_link(linked, refused=refused)  # a write that failed: never said as overwritten, so its other name may still hold it
        _LOG.warning("crypto-erase: overwrite failed for %s (NOT destroyed)", _masked([str(path)])[0])
        return False



def _overwrite_whole(path: Path, fd: int, *, linked: os.stat_result | None, refused: bool, zeros: bool, capped: bool) -> bool:
    """:func:`_overwrite`'s whole rewrite (R797, row 332): the data regions of ``fd`` only, the disk reserve kept unless
    ``capped`` is False, then fsync. Closes ``fd``. A file with another name is noted as written only once every byte of it is
    (Opus read, row 438); a stop is "partially overwritten" and False."""
    ident: tuple[int, int] | None = None
    try:
        with contextlib.suppress(OSError):
            st = os.fstat(fd)
            ident = (st.st_dev, st.st_ino)
        written, total, stop = _rewrite_fd(fd, zeros=zeros, capped=capped, where=str(path.parent))
    finally:
        os.close(fd)
    if stop:
        _note_link(linked, refused=refused)  # never said as overwritten, so its other name may still hold it
        if written > 0:  # nothing written is "not overwritten" (Revision 3), never "partially" (security read A)
            _note_partial(path, written, total, stop, ident)
        return False
    _note_link(linked, keyed=True)  # None (one name): nothing to note
    _clear_partial(path, ident)  # rewritten in full by this later pass: never said as partial (Opus read of row 332)
    return True


def _verified_on(fd: int, st: os.stat_result, check: Callable[[os.stat_result], bool]) -> bool:
    """R841: ``check`` cleared the file ``st`` describes and its link count, read again on the same descriptor, has not changed
    since (a count that changed cannot be reconciled). Closes ``fd`` before any error leaves (security read of row 438)."""
    try:
        return bool(check(st)) and os.fstat(fd).st_nlink == st.st_nlink
    except BaseException:
        os.close(fd)
        raise


def _data_regions(fd: int, size: int) -> list[tuple[int, int]] | None:
    """R797: the ``(start, end)`` regions of an open file that hold data, read with ``SEEK_DATA``/``SEEK_HOLE``; ``None`` where the
    platform or the file system cannot say (the caller then rewrites the logical size, keeping the disk reserve)."""
    seek_data, seek_hole = getattr(os, "SEEK_DATA", None), getattr(os, "SEEK_HOLE", None)
    if seek_data is None or seek_hole is None:
        return None
    regions: list[tuple[int, int]] = []
    off = 0
    try:
        while True:
            if off >= size:
                break
            try:
                start = os.lseek(fd, off, seek_data)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break  # no data past ``off``
                raise
            end = min(os.lseek(fd, start, seek_hole), size)
            if end > start:
                regions.append((start, end))
            off = max(end, start + 1)
    except OSError:
        return None
    return regions


def _fd_free_bytes(fd: int) -> int | None:
    try:
        st = os.fstatvfs(fd)
    except (OSError, AttributeError):
        return None
    return st.f_bavail * st.f_frsize


def _free_space(fd: int, where: str | None) -> int | None:
    """The free bytes of the drive ``fd`` is on: ``fstatvfs`` on the descriptor, else (Windows has no ``fstatvfs``; security read B,
    row 332) ``shutil.disk_usage`` of the folder ``where`` the file is in; None when neither can be read."""
    free = _fd_free_bytes(fd)
    if free is None and where is not None:
        with contextlib.suppress(OSError):
            free = shutil.disk_usage(where).free
    return free


def _rewrite_fd(fd: int, *, zeros: bool = False, capped: bool = True, limit: int | None = None,
                deadline: float | None = None, where: str | None = None, between: Callable[[], object] | None = None,
                ) -> tuple[int, int, str | None]:
    """R815 / R797: rewrite in place every byte of the open regular file ``fd`` that holds data, then fsync; every other name of
    the same file is covered by the same write. The regions come from :func:`_data_regions`; where they cannot be read, the logical
    size is rewritten; either way the rewrite stops before the drive's free space would fall under :data:`_DISK_RESERVE`. Returns
    ``(written, total, stop)``: ``stop`` is None when every byte was written, else ``"reserve"``, ``"deadline"`` or
    ``"write_failed"``. Never closes ``fd`` (R789: the caller keeps it until the app's own connections are closed). Never raises.

    Row 332 (R797 (a)): ``capped`` False (key material, and the logs that hold copies of the salt page) is never held to the
    reserve, though it too skips holes. ``limit`` stops at that many bytes from the start (a held file's size when it was kept);
    ``deadline`` (time.monotonic) stops a held file's rewrite at its bound, said as ``"deadline"``. The first page (a salt page
    wherever the file is an encrypted database) is written before any reserve check, so a nearly full drive never leaves it (security
    read B). ``between`` is called before each chunk (row 1610; it never writes through ``fd``). ``where`` is the file's folder, for the free space where ``fstatvfs`` cannot be read. The file is synced before its data
    regions are read, so data not yet flushed is never taken for a hole."""
    written = total = 0
    stop: str | None = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return 0, 0, "write_failed"
        size = st.st_size if limit is None else min(st.st_size, limit)
        with contextlib.suppress(OSError):
            os.fsync(fd)  # security read B: a file system may report dirty, unflushed data as a hole (OpenZFS 2.2.0-2.2.1)
        regions = _data_regions(fd, size)
        regions = [(0, size)] if regions is None else regions
        regions = [(start, min(end, size)) for start, end in regions if start < size]
        total = sum(end - start for start, end in regions)
        for start, end in regions:
            os.lseek(fd, start, os.SEEK_SET)
            pos = start
            while True:
                behind = _moving()
                if behind:
                    os.fsync(fd)  # row 1613: a small chunk at a time, so that a slow drive is seen to get on
                if pos >= end:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    stop = "deadline"
                    break
                if between is not None:
                    between()
                n = min(_BEHIND_CHUNK if behind else _CHUNK, end - pos)
                head = pos < _SQLCIPHER_PAGE1
                if head:
                    n = min(n, _SQLCIPHER_PAGE1 - pos)  # the first page alone, never held to the reserve (R797 (a))
                # Every other chunk, both ways: the logical size may reach holes, and on a copy-on-write file system (APFS, btrfs,
                # ZFS) even a rewrite in place takes new blocks.
                if capped and not head:
                    free = _free_space(fd, where)
                    if free is None or free - n < _DISK_RESERVE:
                        stop = "reserve"
                        break
                _moving()
                done = os.write(fd, bytes(n) if zeros else os.urandom(n))
                if done <= 0:
                    raise OSError("nothing written")
                pos += done
                written += done
            if stop:
                break
        os.fsync(fd)
    except OSError:
        stop = stop or "write_failed"
    if stop and stop != "deadline":
        _LOG.warning("crypto-erase: a rewrite stopped (only partially overwritten: %d of %d bytes; stopped: %s)", written, total, stop)
    return written, total, stop


def rewrite_one_file(fd: int, where: str | None) -> tuple[int, int, str | None]:
    """Rows 1046/1048 (R1035, R1036, R1039): the erase's own per-file rewrite (:func:`_rewrite_fd`, R797: data regions only, the
    first page first, the disk reserve kept) for one leftover copy the user deletes by hand, through a descriptor the caller opened
    read-write and matched to the file it judged. ``(written, total, stop)``; ``stop`` None only when every byte was written. Never
    closes ``fd``. Never raises."""
    return _rewrite_fd(fd, capped=True, where=where)


#: R815: the files of one SQLite store, the main file first.
_STORE_PARTS = ("", "-wal", "-journal", "-shm")


def _pin_file(p: Path) -> tuple[int, int, int, int, str] | str:
    """R815/R817: the identity of ``p`` itself (never through a link) and of the folder it is really in: ``(device, inode, folder's
    device, folder's inode, folder's real path)``; or why it cannot be read: ``"absent"`` (not there) or ``"unidentified"`` (there,
    but not a regular file, or not readable)."""
    try:
        folder = os.path.realpath(p.parent)
        st, fst = os.lstat(os.path.join(folder, p.name)), os.stat(folder)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unidentified"
    if not stat.S_ISREG(st.st_mode):
        return "unidentified"
    return (st.st_dev, st.st_ino, fst.st_dev, fst.st_ino, folder)


def _untouched(reason: str) -> dict:
    return {"state": "not_overwritten", "reason": reason, "other_names": 0, "deleted": False, "touched": False, "_held": [],
            "header": None, "form": "unknown"}


def _take_record(folder: Path, dfd: int | None = None) -> tuple[bytes | None, str]:
    """R820 (3) / R828 (2): the at-rest record beside a store, in the erase's key-material pass: read (no-follow, a regular file
    only, at most :data:`src.database.at_rest_state.RECORD_MAX_BYTES`), then OVERWRITTEN in place and fsynced, then unlinked, before
    any bulk work. Through the folder handle ``dfd`` when one is kept, else by path. Returns ``(bytes, outcome)``: the bytes only
    when the file was the app's size; ``outcome`` is ``"absent"`` (no regular file of the app's size at the name: a link or anything
    else there is never followed or written), ``"destroyed"`` (overwritten AND unlinked) or ``"left"`` (either failed, or another
    file took its place between the look and the open: never said as destroyed). Never creates anything; never raises."""
    temps = _drop_record_lock(folder, dfd)
    raw, outcome = _take_record_file(folder, dfd)
    # a write copy left behind is key material possibly remaining: said as left, never as destroyed or absent (security read)
    return raw, (_worse_record(outcome, temps) or outcome)


def _take_record_file(folder: Path, dfd: int | None) -> tuple[bytes | None, str]:
    """The record file itself, for :func:`_take_record`."""
    from src.database.at_rest_state import RECORD_MAX_BYTES, RECORD_NAME

    name: str = RECORD_NAME if dfd is not None else str(folder / RECORD_NAME)
    try:
        lst = os.lstat(name, dir_fd=dfd)
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "left"
    if not stat.S_ISREG(lst.st_mode) or lst.st_size > RECORD_MAX_BYTES:
        # not the app's record (it writes a small regular file): never followed or written here, left to the steps for any other
        # file; but something IS at the name, so it is said as left, never as absent (security reads, row 400)
        return None, "left"
    if lst.st_nlink != 1:
        # another name holds the same file (security read 2): overwriting would write into that other file, and unlinking this
        # name would leave the contents reachable. Never written or removed; never said as destroyed.
        return None, "left"
    flags = (os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
             | getattr(os, "O_BINARY", 0))
    try:
        fd = os.open(name, flags, dir_fd=dfd)
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        _LOG.warning("crypto-erase: the at-rest record could not be overwritten (key material may remain)")
        _unlink_if_same(name, dfd, lst)  # a read-only record still loses its name (Opus read, row 400); said as left all the same
        return None, "left"
    raw: bytes | None = None
    overwritten = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (lst.st_dev, lst.st_ino) or st.st_nlink != 1:
            return None, "left"  # another file swapped in between the look and the open: never read, written or removed
        chunks: list[bytes] = []
        got = 0
        # ``while True: if not <wanted>: break``, the guard-clause form (src/utils/interrupts.py; R161/R163)
        while True:
            if got > RECORD_MAX_BYTES:
                break
            b = os.read(fd, RECORD_MAX_BYTES + 1 - got)
            if not b:
                break
            chunks.append(b)
            got += len(b)
        raw = b"".join(chunks) if got <= RECORD_MAX_BYTES else None
        size = max(st.st_size, got)
        os.lseek(fd, 0, os.SEEK_SET)
        done = 0
        while True:
            if done >= size:
                break
            n = os.write(fd, os.urandom(min(_CHUNK, size - done)))
            if n <= 0:
                raise OSError("nothing written")
            done += n
        os.fsync(fd)
        overwritten = True
    except OSError:
        overwritten = False
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)  # before the unlink: an open file cannot be removed on Windows; a failed close never stops the pass
    if not overwritten:
        _LOG.warning("crypto-erase: the at-rest record could not be overwritten (key material may remain)")
        _unlink_if_same(name, dfd, lst)  # still unlinked when its name holds the same file (Opus read, row 400): said as left
        return raw, "left"
    try:
        again = os.lstat(name, dir_fd=dfd)
        if (again.st_dev, again.st_ino) != (lst.st_dev, lst.st_ino):
            return raw, "left"  # its name now holds another file: never removed
        os.unlink(name, dir_fd=dfd)
    except FileNotFoundError:
        pass
    except OSError:
        _LOG.warning("crypto-erase: the at-rest record was overwritten but could not be removed (key material may remain)")
        return raw, "left"
    return raw, "destroyed"


def _unlink_if_same(name: str, dfd: int | None, lst: os.stat_result) -> None:
    """Unlink ``name`` only while it still holds the file ``lst`` describes. Never raises."""
    with contextlib.suppress(OSError):
        again = os.lstat(name, dir_fd=dfd)
        if (again.st_dev, again.st_ino) == (lst.st_dev, lst.st_ino):
            os.unlink(name, dir_fd=dfd)


def _read_at(fd: int, n: int, offset: int) -> bytes:
    """``n`` bytes at ``offset`` through a kept descriptor: ``os.pread`` where it exists, else seek then read (Windows has no
    ``os.pread``; an AttributeError there would end the erase, which catches only OSError)."""
    if hasattr(os, "pread"):
        return os.pread(fd, n, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, n)


def _write_at(fd: int, data: bytes, offset: int) -> int:
    """``data`` written at ``offset`` through a kept descriptor, in full where the platform allows: the bytes written. Seek then
    write (no ``os.pwrite`` on Windows); raises OSError like the call it replaces."""
    os.lseek(fd, offset, os.SEEK_SET)
    done = 0
    # ``while True: if not <wanted>: break``, the guard-clause form (src/utils/interrupts.py; R161/R163)
    while True:
        if done >= len(data):
            break
        k = os.write(fd, data[done:])
        if k <= 0:
            break
        done += k
    return done


def _record_names_main(raw: bytes | None, ident: tuple[int, int], head: bytes | None) -> bool:
    from src.database.at_rest_state import record_names_identity

    try:
        return record_names_identity(raw, ident, head)
    except Exception:  # noqa: BLE001 - an unreadable record is "could not be determined" (R820 (1))
        return False


def _head_of(fd: int) -> bytes | None:
    """The first 16 bytes of a kept main file, in one bounded read (None when they cannot be read in full)."""
    try:
        head = _read_at(fd, len(_SQLITE_MAGIC), 0)
    except OSError:
        return None
    return head if len(head) == len(_SQLITE_MAGIC) else None


def _page_size_of(fd: int) -> int | None:
    """R840: the page size a kept plaintext main file's header states (bytes 16-17, big-endian, 1 meaning 65536), or None when it
    cannot be read or is not one SQLite allows (a power of two from 512 to 65536)."""
    try:
        raw = _read_at(fd, 18, 0)
    except OSError:
        return None
    if len(raw) != 18 or raw[:16] != _SQLITE_MAGIC:
        return None
    size = struct.unpack(">H", raw[16:18])[0]
    size = 65536 if size == 1 else size
    return size if 512 <= size <= 65536 and size & (size - 1) == 0 else None


def _wal_checksum(data: bytes, big: bool) -> tuple[int, int]:
    """SQLite's WAL checksum over ``data`` (a multiple of 8 bytes), in the byte order the header's magic names."""
    s0 = s1 = 0
    fmt = ">2I" if big else "<2I"
    for x0, x1 in struct.iter_unpack(fmt, data):
        s0 = (s0 + x0 + s1) & 0xFFFFFFFF
        s1 = (s1 + x1 + s0) & 0xFFFFFFFF
    return s0, s1


def _log_tied(fd: int, suffix: str, page_size: int | None) -> bool:
    """R840: whether the log or journal open on ``fd`` carries a valid SQLite header (read through that descriptor) stating the
    pinned store's ``page_size``. A WAL: its magic, format 3007000, that page size and its own header checksum; a rollback journal:
    its magic, a power-of-two sector size and that page size. A zeroed or partial header is never tied. Never raises."""
    if page_size is None:
        return False
    try:
        raw = _read_at(fd, 32 if suffix == "-wal" else 28, 0)
    except OSError:
        return False
    if suffix == "-wal":
        if len(raw) != 32:
            return False
        magic, version, size = struct.unpack(">3I", raw[:12])
        if magic not in (0x377F0682, 0x377F0683) or version != 3007000 or size != page_size:
            return False
        return _wal_checksum(raw[:24], magic & 1 == 1) == struct.unpack(">2I", raw[24:32])
    if len(raw) != 28 or raw[:8] != bytes.fromhex("d9d505f920a163d7"):
        return False
    sector, size = struct.unpack(">2I", raw[20:28])
    return size == page_size and sector >= 512 and sector & (sector - 1) == 0


def _header_of(fd: int) -> str | None:
    """R819 (d): what the first bytes of a kept main file say, in one bounded read (R820 (2)): ``"sqlite"`` (SQLite's own header:
    plaintext, whatever any record says), ``"other"`` (anything else: never by itself evidence of encryption), or None when they
    cannot be read in full."""
    try:
        return _header_kind(_read_at(fd, len(_SQLITE_MAGIC), 0))
    except OSError:
        return None


def _header_kind(head: bytes) -> str | None:
    """R820 (1): a short read is "could not be determined" (None), never "other"."""
    if len(head) < len(_SQLITE_MAGIC):
        return None
    return "sqlite" if head == _SQLITE_MAGIC else "other"


def _fast_destroy(fd: int, kind: str) -> tuple[int, bool]:
    """R817 (2), as Plan read it (2026-11-24): what step 1 always destroyed at once, done through the kept handle before the unlink,
    so nothing is slower or weaker than before: the main file's first page (random), the -shm head (zeros), a -wal or -journal whole
    (:func:`_rewrite_fd`). Returns ``(bytes written, whether the part is now rewritten in full)``. Never raises."""
    if kind == "whole":
        # R797 (a): a log holds copies of the salt page, so it is never held to the disk reserve (security read A of row 332)
        written, _total, stop = _rewrite_fd(fd, capped=False)
        return written, stop is None
    try:
        size = min(os.fstat(fd).st_size, _SQLCIPHER_PAGE1)
        os.lseek(fd, 0, os.SEEK_SET)
        done = os.write(fd, bytes(size) if kind == "shm" else os.urandom(size)) if size else 0
        os.fsync(fd)
        return done, False
    except OSError:
        return 0, False


#: Row 610 (R902): said BEFORE an erase is confirmed, where the erase cannot rewrite an unencrypted main database's body (the
#: first-page fallback, R817 (4): Windows); the panic page says the same words, translated.
FIRST_PAGE_ONLY_NOTICE = ("On this system, the erase overwrites only the first page of an unencrypted main database; the rest of that "
                          "file is deleted but not overwritten, so it may be recoverable from the disk.")


def first_page_only_notice(main_db: Path | None = None, *, check: bool = False) -> str | None:
    """Row 610: :data:`FIRST_PAGE_ONLY_NOTICE` where the erase takes the first-page fallback, else None. With ``check``, also None
    when ``main_db`` is known absent (nothing there for it to speak of). Never raises."""
    try:
        if plaintext_body_rewrite_supported():
            return None
        if check and main_db is not None and not os.path.lexists(main_db):
            return None
    except Exception:  # noqa: BLE001 - a notice never stops the question it precedes; said when in doubt
        pass
    return FIRST_PAGE_ONLY_NOTICE


def plaintext_body_rewrite_supported() -> bool:
    """Whether this platform takes the R817 path (an open file unlinked through its folder's handle, the body rewritten after the
    delete) rather than the first-page fallback (R817 (4))."""
    return os.name == "posix" and os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd


def _open_and_unlink_plain(db: Path, pin: tuple[int, int, int, int, str] | str, generation: int, missed: list[str]) -> dict:
    """:func:`_open_and_unlink_plain_at`, with what became of the app's at-rest record (R828 (2)) as ``record_state`` on every
    answer, the untouched ones included."""
    taken: dict = {}
    rec = _open_and_unlink_plain_at(db, pin, generation, missed, taken)
    if "state" in taken:
        rec["record_state"] = taken["state"]
    if taken.get("raw"):
        rec["_record_raw"] = taken["raw"]  # in memory only, for the copies' evidence (R823); never reported
    return rec


def _open_and_unlink_plain_at(db: Path, pin: tuple[int, int, int, int, str] | str, generation: int, missed: list[str],
                              taken: dict) -> dict:
    """R817 (1): a main database KNOWN to be plaintext. Its folder is opened no-follow and checked against ``pin`` (read before the
    erase opened anything); each part is opened no-follow through that folder handle, checked to be a regular file (the main file
    the very one pinned, a sidecar on the same device), kept, its first page / log destroyed at once (:func:`_fast_destroy`) and
    unlinked through the folder handle at once. Its contents are rewritten in full through the kept handle only at the end of the
    erase (:func:`_rewrite_plain`). A main file that is gone, cannot be identified, is a link or is another file is never touched
    (``touched`` False: the caller leaves it to the steps that handle any other file). Where an open file cannot be unlinked
    (Windows, which this code opens without share-delete) the order is the old one, first page then unlink (R817 (4)).

    Returns the store's record: ``state`` (None until rewritten), ``reason``, ``other_names`` (hard links, a count), ``deleted``,
    ``touched`` and, private to the erase, ``_held`` as ``[[fd, kind, (dev, ino), written, done]]``."""
    if isinstance(pin, str):
        return _untouched(pin)
    if not plaintext_body_rewrite_supported():
        return _first_page_fallback(db, pin)
    dev, ino, fdev, fino, folder = pin
    try:
        dfd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except (FileNotFoundError, NotADirectoryError):
        return _untouched("absent")
    except OSError:  # a link at the folder's place (never followed) or a folder that cannot be opened
        return _untouched("unidentified")
    rec = _untouched("")
    rec.update(state=None, reason=None)  # said only once the body rewrite ran, or was left (finish_plaintext_rewrite)
    folder_ok = False
    try:
        try:
            fst = os.fstat(dfd)
        except OSError:
            return _untouched("unidentified")
        if (fst.st_dev, fst.st_ino) != (fdev, fino):
            return _untouched("changed")  # another folder (another drive) at that place
        folder_ok = True
        deleted = True
        head16: bytes | None = None
        page_size: int | None = None
        # The main file first (its identity decides everything), then the log index (its head zeroed, so no connection trusts it
        # again), then the logs, as step 1's passes order them.
        raw_rec: bytes | None = None
        for suffix in ("", "-shm", "-wal", "-journal"):
            if suffix != "" and "state" not in taken:
                # R828 (2) as the coordinator ordered it: the main file's first page, THEN the record (microseconds, and on an
                # install a build between R820 and R828 wrote, real key material), THEN the logs, which can be long and stopped.
                raw_rec, taken["state"] = _take_record(Path(folder), dfd)
                taken["raw"] = raw_rec
            name = db.name + suffix
            kind = "head" if suffix == "" else ("shm" if suffix == "-shm" else "whole")
            try:
                fd = os.open(name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                             | getattr(os, "O_BINARY", 0),
                             dir_fd=dfd)
            except FileNotFoundError:
                if suffix == "":
                    return _untouched("absent")
                continue  # a sidecar that is not there (a connection closing removes its log): nothing to do
            except OSError as exc:
                if exc.errno == errno.ELOOP:  # a link at the name: never followed
                    if suffix == "":
                        return _untouched("changed")
                    with contextlib.suppress(OSError):
                        os.unlink(name, dir_fd=dfd)  # the link itself goes; its target is never written
                    rec["reason"] = rec["reason"] or "changed"  # the store's own part was not there to rewrite: never "in full"
                    continue
                if suffix == "":
                    return _untouched("unidentified")
                missed.append(name)  # existed, could not be kept: the holder check cannot ask it (R792)
                rec["reason"] = rec["reason"] or "write_failed"
                try:
                    os.unlink(name, dir_fd=dfd)  # R817 (4): deletion is never traded for the rewrite
                except FileNotFoundError:
                    pass
                except OSError:
                    deleted = False
                    _note_left(rec, None, name, dfd)  # never checked, so never written by path later either
                continue
            try:
                st = os.fstat(fd)
            except OSError:
                st = None
            # A sidecar with other names may be a link to a file that is not the store's (security read): never written. R840: a log
            # or journal is the store's, whatever its other name, only when its own header (read through this descriptor) is a valid
            # one of SQLite's whose page size is the pinned store's.
            tied = st is not None and stat.S_ISREG(st.st_mode) and suffix in ("-wal", "-journal") and st.st_nlink > 1 \
                and _log_tied(fd, suffix, page_size)
            if tied and st is not None:
                _note_link(st, keyed=True)
            if st is None or not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (dev, ino) and suffix == "" \
                    or st.st_dev != dev or suffix != "" and st.st_nlink > 1 and not tied:
                if suffix in ("-wal", "-journal"):
                    _note_link(st, refused=True)  # R840: a log of the plaintext store holds articles; not tied, so left
                # Never written: another file, a FIFO, socket or device, a file on another device, or one that cannot be looked at.
                if st is not None and not stat.S_ISREG(st.st_mode):
                    os.close(fd)
                else:
                    # A regular file (or one fstat could not read) may be a file this process's pool still has open: closing this
                    # descriptor would drop the pool's locks on it (R789). Kept, never written (cap 0), let go by the late pass.
                    _HELD.setdefault(generation, []).append((fd, "keep", 0))
                if suffix == "":
                    return _untouched("changed")
                rec["reason"] = rec["reason"] or ("write_failed" if st is None else "changed")  # never "in full" (security read)
                deleted = False  # left at its name; step 6 or a later look may still find it gone
                _note_left(rec, st, name, dfd)
                continue
            if suffix == "":
                rec["other_names"] = max(0, st.st_nlink - 1)
                rec["touched"] = True
                rec["header"] = _header_of(fd)  # R819 (d): through the handle just kept, before its first page is destroyed
                head16 = _head_of(fd)  # row 400: its first 16 bytes (the salt), matched against the record's
                page_size = _page_size_of(fd)  # R840: what ties a log with another name to this store
                rec["form"] = "plain" if rec["header"] == "sqlite" else "unknown"  # R819 (4): SQLite's own header, else not known
                # row 617 (R905 as amended): the body's own evidence, read through the kept handle before any byte of it is written
                rec["body_keyed"] = rec["header"] == "other" and _body_looks_keyed(fd)
            # Kept with this wipe's descriptors at once (R817 (3)): closed only by the late pass, after the app's own pool on the
            # store, and seen by the holder rule; never left open if the erase stops before the rewrite.
            _HELD.setdefault(generation, []).append((fd, kind, st.st_size + _HELD_GROWTH))
            written, done = _fast_destroy(fd, kind)
            rec["_held"].append([fd, kind, (st.st_dev, st.st_ino), written, done])
            try:
                os.unlink(name, dir_fd=dfd)
            except FileNotFoundError:
                pass
            except OSError:
                deleted = False
                _note_left(rec, st, name, dfd)  # rewritten through its handle; the walks of the folder only remove the name
                _LOG.warning("crypto-erase: could not delete a file of an unencrypted store")
        rec["deleted"] = deleted
        # R820 (3): the app's record beside the store, read once the main file's first page is destroyed (the key is gone), before
        # its logs (above), through the pinned folder's handle, no-follow, a regular file only, size-bounded; overwritten and
        # unlinked in the key-material pass, before any bulk work (R828 (2)).
        if "state" not in taken:
            raw_rec, taken["state"] = _take_record(Path(folder), dfd)
            taken["raw"] = raw_rec
        rec["record_ok"] = rec["touched"] and _record_names_main(raw_rec, (dev, ino), head16)
        return rec
    finally:
        if folder_ok and "state" not in taken:
            # R820 (3) / R828 (2): the app's record goes even when the file at the path is not the store, but only in the pinned
            # folder, through its handle: a folder that is not the pinned one (a link, another drive) holds another store's record
            # (delta security read, row 396).
            taken["raw"], taken["state"] = _take_record(Path(folder), dfd)
        os.close(dfd)


def _fast_destruction_complete(rec: dict) -> bool:
    """R820 (1), the security reads' check: "encrypted" on the plaintext path skips the body rewrite, so it is said only when the
    fast destruction reached every copy of the key material step 1 would have: the main file's first page written, each log written
    whole, and no part of the store refused or left at its name (a log with another name is never written there, and may hold page
    1's salt). Anything less is "could not be determined", with the full rewrite."""
    if rec.get("reason") is not None or rec.get("_left"):
        return False
    head = False
    for _fd, kind, _ident, written, done in rec.get("_held", []):
        if kind == "head":
            head = written >= len(_SQLITE_MAGIC)  # at least the 16-byte salt, never a short write
            if not head:
                return False
        elif kind == "whole" and not done:
            return False
    return head


def _note_left(rec: dict, st: os.stat_result | None, name: str, dfd: int) -> None:
    """A file of the plaintext store left at its name by :func:`_open_and_unlink_plain` (refused, or its unlink failed), by its
    identity: the later walks of the data folder (5b, step 6) only remove the name of such a file, never write it by path (it may
    be a file that is not the store's, reached through another name). By identity, never by spelling: the walks spell the data
    folder their own way (security read)."""
    if st is None:
        try:
            st = os.lstat(name, dir_fd=dfd)
        except OSError:
            return
    rec.setdefault("_left", set()).add((st.st_dev, st.st_ino))


def _identity_at(p: Path, at: _At | None = None) -> tuple[int, int] | None:
    """Row 602: the (device, inode) at ``p`` itself (a link is never followed), in the walk's folder with ``at``; None unreadable."""
    try:
        st = os.lstat(p) if at is None else os.stat(at.name, dir_fd=at.dfd, follow_symlinks=False)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _left_by_erase(rec: dict | None, p: Path, at: _At | None = None) -> bool:
    """Whether ``p`` is a file of the plaintext store :func:`_open_and_unlink_plain` left at its name (see :func:`_note_left`).
    With ``at`` (row 387), the name is looked at in the folder the walk holds a handle on."""
    left = rec.get("_left") if rec else None
    if not left:
        return False
    try:
        st = os.lstat(p) if at is None else os.stat(at.name, dir_fd=at.dfd, follow_symlinks=False)
    except OSError:
        return False
    return (st.st_dev, st.st_ino) in left


def _first_page_fallback(db: Path, pin: tuple[int, int, int, int, str]) -> dict:
    """R817 (4): where an open file cannot be unlinked (no share-delete open here), the old order: the first page overwritten (a log
    whole, a log index's head zeroed), then the unlink; said as "had its first page overwritten". Deletion is never traded."""
    if _pin_file(db) != pin:
        return _untouched("changed")
    rec = _untouched("")
    rec.update(reason=None, touched=True)
    with contextlib.suppress(OSError):
        rec["other_names"] = max(0, os.lstat(db).st_nlink - 1)
    fallback_head: bytes | None = None
    try:
        # R819 (d) / R820 (2): the first bytes in one bounded, unbuffered read, before its first page is overwritten. Row 371:
        # non-blocking, so a FIFO (or a device) swapped in at the name after the pin is never waited on; it is not the file pinned
        fd = os.open(db, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOCTTY", 0))
        try:
            st = os.fstat(fd)  # the very file pinned, never a file swapped in or reached through a link
            same = stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == pin[:2]
            raw16 = os.read(fd, len(_SQLITE_MAGIC)) if same else None
            rec["header"] = _header_kind(raw16) if raw16 is not None else None
            fallback_head = raw16 if raw16 is not None and len(raw16) == len(_SQLITE_MAGIC) else None
        finally:
            os.close(fd)
    except OSError:
        rec["header"] = None
    rec["form"] = "plain" if rec["header"] == "sqlite" else "unknown"
    deleted, head_ok = True, False
    raw: bytes | None = None
    for suffix in _STORE_PARTS:
        if suffix != "" and "record_state" not in rec:
            raw, rec["record_state"] = _take_record(db.parent)  # R828 (2): after the first page, before the logs
        p = db.with_name(db.name + suffix)
        if not os.path.lexists(p):
            continue
        whole = suffix in ("-wal", "-journal")
        # R840: the main file is the pinned store; a sidecar with another name is not tied here (this path reads no header), so it
        # is neither written nor removed
        # the main file only while the descriptor written is the pinned one (security read of row 438: never judged on another open)
        ok = _overwrite(p, keyed=(lambda st: (st.st_dev, st.st_ino) == pin[:2]) if suffix == "" else False, refused=True,
                        head_bytes=None if whole else _SQLCIPHER_PAGE1, zeros=suffix == "-shm", unverified="refused",
                        capped=not whole)  # R797 (a): its log is never held to the disk reserve (security read A of row 332)
        if ok is None:
            rec["reason"] = rec["reason"] or "changed"
            continue
        if suffix == "":
            head_ok = ok
        elif not ok:
            rec["reason"] = rec["reason"] or "write_failed"
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            deleted = False
    rec["state"] = "first_page" if head_ok else "not_overwritten"
    rec["reason"] = None if head_ok and rec["reason"] is None else (rec["reason"] or "write_failed")
    rec["deleted"] = deleted
    if "record_state" not in rec:
        raw, rec["record_state"] = _take_record(db.parent)  # R820 (3) / R828 (2): overwritten and unlinked, before any bulk work
    rec["record_ok"] = head_ok and _record_names_main(raw, pin[:2], fallback_head)
    if raw:
        rec["_record_raw"] = raw  # in memory only, for the copies' evidence (R823); never reported
    return rec


def _folder_is_pinned(db: Path, pin: tuple[int, int, int, int, str] | str | None) -> bool:
    """Whether the folder at ``db``'s parent is, without following a link, the folder pinned before the erase. Never raises."""
    if not isinstance(pin, tuple):
        return False
    try:
        st = os.lstat(pin[4])
    except OSError:
        return False
    try:
        same_place = os.path.realpath(db.parent) == pin[4]  # both resolved: a link or junction above the folder is no mismatch
    except (OSError, ValueError):
        return False
    return stat.S_ISDIR(st.st_mode) and (st.st_dev, st.st_ino) == (pin[2], pin[3]) and same_place


def _worse_record(a: str | None, b: str | None) -> str | None:
    """Of two outcomes of :func:`_take_record`, the one to say: "left" over "destroyed" over "absent" (R828 (2))."""
    order = {None: 0, "absent": 1, "destroyed": 2, "left": 3}
    return a if order.get(a, 3) >= order.get(b, 3) else b


def _drop_record_beside(db: Path, raws: list[bytes] | None = None) -> str:
    """R820 (3) / R828 (2): overwrite and remove the at-rest record beside ``db`` (:func:`_take_record`, by path: a link is never
    followed). Returns its outcome; its bytes, when read, are kept in ``raws`` (memory only) for the copies' evidence (R823). Never
    raises."""
    raw, state = _take_record(db.parent)
    if raw and raws is not None:
        raws.append(raw)
    return state


def _drop_record_temps(folder: Path, dfd: int | None = None) -> str:
    """A record's leftover write copies (``<record>.tmp.<pid>.<thread>``, ``file_lock.temp_name``: a crash between the write and
    the swap leaves one) are overwritten and unlinked with it, a regular file with one name only, never through a link (security
    read, row 400). Written with ``lseek`` + ``write`` (no ``os.pwrite`` on Windows: Opus read of 0da0c37de). Returns ``"left"``
    when any copy was skipped or not overwritten in full, ``"destroyed"`` when every copy seen was, ``"absent"`` when there was none.
    Never raises."""
    from src.database.at_rest_state import RECORD_MAX_BYTES, RECORD_NAME

    try:
        names = os.listdir(dfd if dfd is not None else folder)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except Exception:  # noqa: BLE001 - a folder that cannot be listed may hold a copy never seen: said as left (security read)
        return "left"
    prefix = RECORD_NAME + ".tmp."
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
    outcome = "absent"
    for n in names:
        if not isinstance(n, str) or not n.startswith(prefix):
            continue
        name = n if dfd is not None else str(folder / n)
        try:
            one = _drop_one_temp(name, dfd, flags, RECORD_MAX_BYTES)
        except Exception:  # noqa: BLE001 - one copy that could not be handled never stops the pass; said as left
            one = "left"
        outcome = _worse_record(outcome, one) or "left"
    return outcome


def _drop_one_temp(name: str, dfd: int | None, flags: int, max_bytes: int) -> str:
    """One record write copy for :func:`_drop_record_temps`: ``"destroyed"`` (overwritten in full, then its name unlinked),
    ``"absent"`` (gone before it was written: nothing overwritten, never said as destroyed; Opus read a2c1c6e44) or ``"left"``."""
    try:
        lst = os.lstat(name, dir_fd=dfd)
    except FileNotFoundError:
        return "absent"
    if not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1 or lst.st_size > max_bytes:
        return "left"  # never written or removed: not a copy the app wrote alone (a copy too large is said as left)
    try:
        fd = os.open(name, flags, dir_fd=dfd)
    except FileNotFoundError:
        return "absent"
    ok = same = False
    try:
        st = os.fstat(fd)
        same = (st.st_dev, st.st_ino) == (lst.st_dev, lst.st_ino) and st.st_nlink == 1 and st.st_size <= max_bytes
        if same:
            size = max(st.st_size, lst.st_size)
            os.lseek(fd, 0, os.SEEK_SET)
            done = 0
            # ``while True: if not <wanted>: break``, the guard-clause form (src/utils/interrupts.py; R161/R163)
            while True:
                if done >= size:
                    break
                k = os.write(fd, os.urandom(min(_CHUNK, size - done)))
                if k <= 0:
                    raise OSError("nothing written")
                done += k
            os.fsync(fd)
            ok = True
    except OSError:
        ok = False
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    if same:
        _unlink_if_same(name, dfd, lst)  # its name, only while it still holds that file; a copy not overwritten in full is said left
    try:
        os.lstat(name, dir_fd=dfd)
        gone = False  # still at its name (a refused unlink, or another file since): never said as destroyed (security read)
    except FileNotFoundError:
        gone = True
    except OSError:
        gone = False
    return "destroyed" if ok and gone else "left"


def _drop_record_lock(folder: Path, dfd: int | None = None) -> str:
    """The record's lock file (``file_lock``'s ``.lock`` beside it) goes with the record: a regular file only, never through a link.
    Returns what :func:`_drop_record_temps` said of the record's write copies. Never raises."""
    from src.database.at_rest_state import RECORD_NAME

    temps = _drop_record_temps(folder, dfd)
    name = RECORD_NAME + ".lock"
    with contextlib.suppress(OSError):
        if dfd is not None:
            if stat.S_ISREG(os.lstat(name, dir_fd=dfd).st_mode):
                os.unlink(name, dir_fd=dfd)
        elif stat.S_ISREG(os.lstat(folder / name).st_mode):
            (folder / name).unlink()
    return temps


def _rewrite_plain(rec: dict, *, may_write: bool, between: Callable[[], object] | None = None) -> None:
    """R817 (1)/(2)/(3): rewrite in full, through its kept handle, every part of a plaintext store not already rewritten in full by
    :func:`_fast_destroy`, after every key, salt page and unlink of the erase, each handle first checked to be the same regular file
    that was unlinked. The handles stay with this wipe's kept descriptors: never closed here (R789). ``may_write`` False (the drive it
    is on changed or went away, R812) rewrites nothing more. Sets ``state`` and ``reason``; a store whose main file was not kept is
    never "overwritten"."""
    held = rec.pop("_held", [])
    if rec["state"] is not None:  # not touched, or the first-page fallback: already said
        return
    stop = rec["reason"]
    head_written = any(e[1] == "head" and e[3] > 0 for e in held)
    written_any = False  # by the body rewrite here; the fast destruction before the unlink is said as "its first page" (R818)
    if not any(e[1] == "head" for e in held):
        stop = stop or "absent"
    for fd, kind, ident, _written, done in held:
        if done:
            continue
        try:
            st = os.fstat(fd)
            same = stat.S_ISREG(st.st_mode) and (st.st_dev, st.st_ino) == ident
        except OSError:
            same = False
        if not may_write:
            stop = stop or "drive"
        elif not same:
            stop = stop or "write_failed"
        else:
            try:
                # R797 (a): its log is never held to the reserve; its body is (final-head security read, row 332)
                written, _total, why = _rewrite_fd(fd, zeros=kind == "shm", capped=kind != "whole", between=between)
            except KeyboardInterrupt:  # R818 (a): a stop partway is said, wherever a report is still made
                stop = "stopped"  # over an earlier reason: the stores that follow are not begun either (row 1610)
                written_any = True
                break
            written_any = written_any or written > 0
            stop = stop or why
    if stop is None:
        rec["state"] = "overwritten"
    else:
        rec["state"] = "partially_overwritten" if written_any else "first_page" if head_written else "not_overwritten"
        rec["reason"] = stop


#: R818 (b): a plaintext store whose files were opened, destroyed at the head and unlinked, waiting for its body rewrite until the
#: app's own pool on it is closed: ``generation -> (record, may_write, the store's paths)``.
_PLAIN_PENDING: dict[int, tuple[dict, bool, list[str]]] = {}
#: R818 (a): called (no argument) as a body rewrite starts; the CLI sets it to print :data:`PLAIN_STORE_NOTICE`.
plain_rewrite_notice: Callable[[], object] | None = None


#: Row 1610: the same for the separate stores: ``generation -> [(file name, record, may_write, the
#: store's paths, the app's own names for it, which a link leads from)]``.
_SEPARATE_PENDING: dict[int, list[tuple[str, dict, bool, list[str], set[str]]]] = {}


def _separate_public(pending: list[tuple[str, dict, bool, list[str], set[str]]]) -> list[dict]:
    return [{"store": name, **_plain_public(rec)} for name, rec, _may, _parts, _called in pending]


def _lane_in_use(name: str) -> bool:
    """Whether this process still has a connection to the lane whose own file name is ``name`` after its pool was closed. The custody log is
    not a lane: each of its writes checks first that its file is still at its name, so none can reach the deleted one. Never raises."""
    try:
        from src.versioned import store as lane_store
        from src.versioned.lanes import all_lanes

        return any(spec.filename == name and lane_store.open_anywhere(spec.kind) for spec in all_lanes())
    except Exception:  # noqa: BLE001 - it only adds a reason to a line
        return True


def _separate_rec(db: Path, fd: int, st: os.stat_result, written: int) -> dict:
    """The record of a store found not to look encrypted once its page 1 is gone and its name was to be deleted: its body is still to be
    rewritten."""
    gone = not os.path.lexists(db)
    rec = _untouched("")
    rec.update(state=None, reason=None, touched=True, deleted=gone, other_names=max(0, st.st_nlink - (0 if gone else 1)),
               _held=[[fd, "head", (st.st_dev, st.st_ino), written, False]])
    return rec


def _is_plaintext_store(db: Path, pin: tuple, generation: int) -> bool:
    """Whether the pinned file's own first bytes are SQLite's (row 1610). Read through a descriptor of its own, asking nothing about any
    other (:func:`src.database.connect.store_reader` looks at every one this process has open, and this runs before the keys go). On
    POSIX the descriptor of a plaintext store is kept with this wipe's own, so closing it drops none of the pool's locks (R789); an
    encrypted one's page 1 is overwritten next, by a descriptor that is closed too. Never raises."""
    try:
        fd = os.open(db, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                     | getattr(os, "O_BINARY", 0))
    except OSError:
        return False
    plain = False
    try:
        st = os.fstat(fd)
        plain = (st.st_dev, st.st_ino) == tuple(pin[:2]) and _header_kind(_read_at(fd, len(_SQLITE_MAGIC), 0)) == "sqlite"
    except Exception:  # noqa: BLE001 - an unread head takes the encrypted path, and the body is looked at after the keys
        plain = False
    finally:
        if plain and os.name == "posix":
            _HELD.setdefault(generation, []).append((fd, "keep", 0))
        else:
            os.close(fd)
    return plain


def _unlink_unwritable(db: Path, pin: tuple, rec: dict) -> None:
    """Row 1610: a store that could not be opened for writing (a read-only file) loses its name all the same (R817 (4): deletion is never
    traded for the rewrite), through its pinned folder's handle and only while the name still leads to the pinned file. ``rec`` then says
    it was not overwritten, and whether it was deleted. Never raises."""
    try:
        dfd = os.open(pin[4], os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return
    try:
        fst, st = os.fstat(dfd), os.stat(db.name, dir_fd=dfd, follow_symlinks=False)
        if (fst.st_dev, fst.st_ino) != tuple(pin[2:4]) or (st.st_dev, st.st_ino) != tuple(pin[:2]):
            return
        rec.update(touched=True, reason="write_failed", other_names=max(0, st.st_nlink - 1))
        os.unlink(db.name, dir_fd=dfd)
        rec["deleted"] = True
    except OSError:
        pass  # said as it stands: not overwritten, and still there
    finally:
        os.close(dfd)


def _overwrite_separate_by_path(db: Path, pin: tuple, form: str, head_ok: bool) -> dict:
    """Row 1610, where an open file cannot be unlinked (Windows): a store that is not shown to be encrypted is overwritten in full by its
    name, the very file pinned only, then deleted. Its first page (``head_ok``: whether that
    write was made) and its logs went before the keys. Never raises."""
    rec = _untouched("")
    rec.update(form=form)
    try:
        with contextlib.suppress(OSError):
            rec["other_names"] = max(0, os.lstat(db).st_nlink - 1)
        partials = _PARTIALS.get()
        before = len(partials) if partials is not None else 0
        ok = _overwrite(db, keyed=lambda st: (st.st_dev, st.st_ino) == pin[:2], refused=True, unverified="refused", pin=pin[:2])
    except _NotThePinned:
        rec["reason"] = "changed"
        return rec
    rec["touched"] = True
    short = partials is not None and len(partials) > before
    rec["state"] = "overwritten" if ok else "partially_overwritten" if short else "first_page" if head_ok else "not_overwritten"
    rec["reason"] = None if ok else "write_failed"
    with contextlib.suppress(OSError):
        os.unlink(db)
    rec["deleted"] = not os.path.lexists(db)
    return rec


#: Row 1610: how often the kept salt pages and logs are written again while a long overwrite runs, as the late pass does once after it.
_MEANWHILE_S = 10.0
#: What :func:`_before_long_rewrite` found, for :func:`finish_holder_check`: ``generation -> other_holder``.
_EARLY_HOLDER: dict[int, str] = {}


def _before_long_rewrite(generation: int) -> Callable[[], None] | None:
    """Row 1610: the overwrite of a store with no key may take minutes, and another store of this erase may be encrypted: its salt page can be
    written back by a commit already under way. So the holder check (R792) runs once BEFORE that overwrite, its answer kept for the
    report, and the returned function, called between the chunks, writes the other kept heads and logs again every
    :data:`_MEANWHILE_S`. It runs under the kept-descriptor lock its caller holds. None when nothing is waiting. Never raises."""
    main = _PLAIN_PENDING.get(generation)
    waiting = [rec for rec in [main[0] if main else None, *(p[1] for p in _SEPARATE_PENDING.get(generation, ()))]
               if rec is not None and rec["state"] is None]
    if not waiting:
        return None
    try:
        shut_out_held(generation)
        _EARLY_HOLDER[generation] = settle_other_holders(generation)
    except Exception:  # noqa: BLE001 - an erase result is never lost to its own bookkeeping
        _EARLY_HOLDER[generation] = HOLDER_UNKNOWN
    own = {e[0] for rec in waiting for e in rec.get("_held", [])}  # never the descriptor being written: its place in the file would move
    due = time.monotonic() + _MEANWHILE_S

    def meanwhile() -> None:
        nonlocal due
        if time.monotonic() < due:
            return
        others = [e for e in list(_HELD.get(generation, ())) if e[0] not in own]
        _rewrite_held(others, close=False, deadline=time.monotonic() + _HOLDER_BOUND_S, bodies=set(_WHOLE_HEADS.get(generation, ())),
                      gen_of={e[0]: generation for e in others})
        due = time.monotonic() + _MEANWHILE_S

    return meanwhile


def _finish_separate(report: dict, generation: int, *, stopped: bool, between: Callable[[], object] | None = None) -> None:
    """Row 1610: rewrite in full, through the kept handles, each separate store that was not shown to be encrypted; after the main database's.
    ``stopped``: the person stopped the erase, so nothing more is written and each store left is said so. Never raises."""
    global plain_notice_now
    pending = _SEPARATE_PENDING.pop(generation, None)
    if not pending:
        return
    said = False
    for _name, rec, may_write, parts, own_names in pending:
        try:
            if rec["state"] is None:
                if stopped:
                    rec["reason"] = "stopped"
                    head = kept(rec.pop("_held", []), _is_head)
                    rec["state"] = "first_page" if head and head[0][3] > 0 else "not_overwritten"
                else:
                    if not said and may_write and callable(plain_rewrite_notice):
                        said = True
                        plain_notice_now = SEPARATE_STORES_NOTICE
                        with contextlib.suppress(Exception):
                            plain_rewrite_notice()
                    with _HELD_LOCK:
                        _rewrite_plain(rec, may_write=may_write, between=between)
                    stopped = rec["reason"] == "stopped"
            if rec["reason"] is None and any(_lane_in_use(n) for n in own_names):
                rec["reason"] = "pool"  # a connection of this app may write into the deleted file until it is closed
            if rec.get("touched") and not rec["deleted"]:
                rec["deleted"] = not any(os.path.lexists(p) for p in parts)
        except KeyboardInterrupt:  # R818 (a): a stop outside the rewrite is said too
            stopped = True
            rec["state"] = rec["state"] or "first_page"
            rec["reason"] = rec["reason"] or "stopped"
        except Exception:  # noqa: BLE001 - an erase result is never lost to its own bookkeeping
            rec["state"] = rec["state"] or "not_overwritten"
            rec["reason"] = rec["reason"] or "write_failed"
        if rec["state"] != "overwritten" or not rec["deleted"]:
            _LOG.warning("CRYPTO-ERASE: a separate unencrypted store was not overwritten in full (%s)", rec["reason"] or "not deleted")
    report["separate_stores"] = _separate_public(pending)


def _plain_public(rec: dict) -> dict:
    return {k: rec.get(k) for k in ("state", "reason", "other_names", "deleted", "touched", "form")}


def _is_head(entry: list) -> bool:
    return entry[1] == "head"


def finish_plaintext_rewrite(report: dict, generation: int, own_open: int | None) -> None:
    """:func:`_finish_main_rewrite`, then the separate stores that were not shown to be encrypted (row 1610)."""
    stopped, between = False, None
    try:
        between = _before_long_rewrite(generation)
    except KeyboardInterrupt:  # a stop before the long part: nothing more is written, and each store left is said so
        stopped = True
    _finish_main_rewrite(report, generation, own_open, between=between, stopped=stopped)
    _finish_separate(report, generation, stopped=stopped or (report.get("plaintext_store") or {}).get("reason") == "stopped", between=between)


def _finish_main_rewrite(report: dict, generation: int, own_open: int | None, *, between: Callable[[], object] | None = None,
                         stopped: bool = False) -> None:
    """R817 (2) / R818 (b): rewrite the body of this wipe's plaintext store, only once the app's own pool on it is closed
    (``own_open == 0``); otherwise, or when that cannot be told, the body is left: "had its first page overwritten", "the rest was
    not overwritten" and why. Under the kept-descriptor lock, so no pass closes a handle mid-write (the late pass waits). Sets
    ``report["plaintext_store"]``. Never raises."""
    global plain_notice_now
    pending = _PLAIN_PENDING.pop(generation, None)
    if pending is None:
        return
    rec, may_write, parts = pending
    try:
        if stopped:
            raise KeyboardInterrupt
        if rec["state"] is None and own_open != 0:
            head = kept(rec.get("_held", []), _is_head)
            rec.pop("_held", None)
            rec["state"] = "first_page" if head and head[0][3] > 0 else "not_overwritten"
            rec["reason"] = rec["reason"] or "pool"
        else:
            # The notice says the file is already deleted: said only when it is (security read).
            if rec["state"] is None and may_write and rec["deleted"] and callable(plain_rewrite_notice):
                plain_notice_now = PLAIN_STORE_NOTICE_UNKNOWN if rec.get("form") == "unknown" else PLAIN_STORE_NOTICE
                with contextlib.suppress(Exception):
                    plain_rewrite_notice()
            with _HELD_LOCK:
                _rewrite_plain(rec, may_write=may_write, between=between)
        if not rec["deleted"] and rec.get("touched"):
            rec["deleted"] = not any(os.path.lexists(p) for p in parts)  # step 6 may have removed one whose unlink failed
    except KeyboardInterrupt:  # R818 (a): a stop outside the rewrite itself (the notice, a check) is said too, never lost
        head = kept(rec.pop("_held", []), _is_head)
        if rec["state"] is None:
            rec["state"] = "first_page" if head and head[0][3] > 0 else "not_overwritten"
        rec["reason"] = "stopped"  # over an earlier reason: the separate stores are then not begun either (row 1610)
    except Exception:  # noqa: BLE001 - an erase result is never lost to its own bookkeeping
        rec["state"] = rec["state"] or "not_overwritten"
        rec["reason"] = rec["reason"] or "write_failed"
    report["plaintext_store"] = _plain_public(rec)
    if rec["state"] != "overwritten" or not rec["deleted"]:
        _LOG.warning("CRYPTO-ERASE: the unencrypted main database was not overwritten in full (%s)", rec["reason"] or "not deleted")


# Descriptors the erase keeps on the files it unlinked, as (fd, kind), one list per wipe (its GENERATION): a transaction
# already under way when the erase ran still holds the unlinked file and, on commit, writes page 1 -- salt included -- into it.
# ``kind`` is "whole" (a -wal or -journal, rewritten whole), "head" (a main file, its salt page) or "shm" (a log index, its
# head zeroed) or "shm_whole" (a recovery copy's log index, R854: rewritten whole, in zeros); ``cap`` bounds every later rewrite of it (its size when kept plus :data:`_HELD_GROWTH`), so a holder that grows
# the file it shares with the erase (a sparse ``ftruncate`` to hundreds of GiB) cannot make a rewrite fill the disk. Per wipe (row 36), so the late pass of one wipe closes its own descriptors and never a second wipe's, whose own
# late pass then comes its full delay after that second erase.
_HELD: dict[int, list[tuple[int, str, int]]] = {}
_HELD_LOCK = threading.Lock()
#: Per wipe, the kept descriptors of segments without evidence that turned "whole": still main files for :func:`shut_out_held`
#: (their lock bytes are taken there, after every open and close, never earlier: Opus read, row 402).
_WHOLE_HEADS: dict[int, set[int]] = {}
#: Row 332 (security read A, Opus read): per wipe, each kept descriptor whose whole rewrite last stopped short, as fd -> (bytes
#: written, bytes it was to write), and the ones the report already counts (:func:`_fold_held_shorts`), so each is said once.
_HELD_SHORT: dict[int, dict[int, tuple[int, int]]] = {}
_HELD_SHORT_SAID: dict[int, set[int]] = {}
_GENERATIONS = itertools.count(1)

# R792. ANOTHER PROCESS holding the store (a second copy of the app, a tool with the database open). Its own descriptors keep
# the unlinked files alive and it can go on committing into them through the erase, putting page 1 -- salt included -- back on
# the disk: measured, a process writing in a loop through the erase left the salt in the log it still held in 5 runs of 5
# without kept descriptors and 1 of 5 with them. The erase never waits on such a process and never signals it. It finds it from
# the locks SQLite takes (every connection holds a shared lock on the main file and on the log index for as long as it is open
# in WAL mode), rewrites through its own kept descriptors while one is seen, for at most _HOLDER_BOUND_S, and says in its result
# when one was still there at the end, or when it could not tell.
#: How long the erase goes on rewriting while another process still holds the store (inline, after every key is destroyed; and
#: again in the panic wipe's late pass before its descriptors are let go). Measured: a rewrite pass of a few-MiB log and the
#: probe take milliseconds, so 2 s is ~20 passes; with no other holder the erase pays two probes per kept file (< 1 ms each) and
#: one more rewrite through them (R796), itself bounded by it.
_HOLDER_BOUND_S = 2.0
_HOLDER_STEP_S = 0.1
#: The erase result's ``other_holder``: no other process was seen holding the store; one was seen holding it at some point of the
#: erase (R796: even one that let go before the end);
#: or whether one did could not be told (Windows, a platform whose lock record is not read here, a probe that failed, a file
#: that could not be kept). Only "none" is a clean result.
HOLDER_NONE, HOLDER_HELD, HOLDER_UNKNOWN = "none", "held", "unknown"
# SQLite's lock bytes (os_unix.c): PENDING_BYTE 0x40000000, then RESERVED, then the 510-byte SHARED range, on the main file;
# the eight WAL locks from byte 120 and the "dead man switch" at 128 on the log index.
_MAIN_LOCKS = (0x40000000, 2 + 510)
_SHM_LOCKS = (120, 9)
#: How far a kept file may grow past its size when kept and still be rewritten whole (a holder's commits through the erase
#: append to the log; the app's own log is cut back to 64 MiB after a checkpoint).
_HELD_GROWTH = 256 * 1024 * 1024


def new_hold_generation() -> int:
    """A number of its own for one wipe's kept descriptors."""
    return next(_GENERATIONS)


def _hold(path: Path, *, whole: bool, generation: int = 0, kind: str | None = None, linked_ok: bool = False,
          pin: tuple[int, int] | None = None) -> bool | None:
    """Keep a descriptor on ``path`` for :func:`rescrub_held`. POSIX only: on Windows an open descriptor would make the
    unlink fail. Returns True when kept, None when there is nothing to keep (no such file), False when an existing file
    could not be kept. With ``pin`` (row 602, Opus read), a file that is not the pinned one is never kept: its late rewrite would
    be a head-only write of a file the verdict never judged. Never raises."""
    if os.name != "posix":
        return False
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                     | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return False
    try:
        st_h = os.fstat(fd)
        regular = stat.S_ISREG(st_h.st_mode)
    except OSError:
        regular = False
    if not regular:  # a FIFO, socket or device is never kept to write to
        os.close(fd)
        return False
    if pin is not None and (st_h.st_dev, st_h.st_ino) != tuple(pin):  # not the file the verdict judged: the pass says what it did
        os.close(fd)
        return None
    if st_h.st_nlink != 1 and not linked_ok:  # R839/R840 (security read of row 438): another name holds it, so the late rewrite
        os.close(fd)                         # never reaches it; the erase's own pass says what it did with it
        return None
    kind = kind or ("whole" if whole else "head")
    try:
        cap = os.fstat(fd).st_size + _HELD_GROWTH
    except OSError:
        cap = _HELD_GROWTH
    # No lock: the erase waits on nothing, and a rescrub of an earlier wipe may hold it for a long rewrite. ``setdefault`` and a
    # list append are atomic, and a pass takes only the entries present when it starts, removing them from the front.
    _HELD.setdefault(generation, []).append((fd, kind, cap))
    return True


def _flock_layout() -> str | None:
    """The ``struct flock`` layout of this platform, or None where it is not read here (the result then says "could not tell")."""
    if sys.platform.startswith("linux"):
        return "hhqqi"  # l_type, l_whence, l_start, l_len, l_pid
    if sys.platform == "darwin":
        return "qqihh"  # l_start, l_len, l_pid, l_type, l_whence
    return None


def _flock(kind: int, start: int, length: int) -> bytes | None:
    layout = _flock_layout()
    if layout is None:
        return None
    if layout == "hhqqi":
        return struct.pack(layout, kind, os.SEEK_SET, start, length, 0)
    return struct.pack(layout, start, length, 0, kind, os.SEEK_SET)


def _other_holder(fd: int) -> bool | None:
    """Whether ANOTHER process holds a lock on the file behind ``fd``: one ``F_GETLK`` over the whole file (it never reports this
    process's own locks, and never changes any). None when it cannot be told. The other process's id is never read out: the
    answer is only yes or no."""
    try:
        import fcntl
    except ImportError:
        return None
    layout = _flock_layout()
    probe = _flock(fcntl.F_WRLCK, 0, 0)
    if layout is None or probe is None:
        return None
    try:
        got = fcntl.fcntl(fd, fcntl.F_GETLK, probe)
    except (OSError, ValueError):
        return None
    lock_type = struct.unpack(layout, got[: struct.calcsize(layout)])[0 if layout == "hhqqi" else 3]
    return lock_type != fcntl.F_UNLCK


def _shut_out(fd: int, kind: str) -> None:
    """R792 (2): one attempt, never waiting, to take SQLite's lock bytes on a kept main file or log index for writing, so a
    process that holds the file open but no lock on it yet (between two transactions) is refused when it next begins one. It
    fails, and the erase carries on, whenever another connection already holds those bytes: that case is what the probe and
    the bounded rewrite are for. POSIX locks belong to the PROCESS, not to the descriptor: closing ANY descriptor this process has
    on the file drops them (the erase's own overwrite of the path, this process's pool closing after the erase), so it is taken
    only through :func:`shut_out_held`, once every such open and close is over. Never raises."""
    try:
        import fcntl
    except ImportError:
        return
    start, length = _MAIN_LOCKS if kind == "head" else _SHM_LOCKS
    req = _flock(fcntl.F_WRLCK, start, length)
    if req is None:
        return
    with contextlib.suppress(OSError, ValueError):
        fcntl.fcntl(fd, fcntl.F_SETLK, req)


def shut_out_held(generation: int) -> None:
    """Take the lock bytes of every kept main file and log index of one wipe (see :func:`_shut_out`). Called after the erase has
    finished opening and closing those paths, and on the panic path after its pool is closed, or the close would undo it."""
    whole_heads = _WHOLE_HEADS.get(generation, set())
    for fd, kind, _cap in list(_HELD.get(generation, ())):
        if kind in ("head", "shm"):
            _shut_out(fd, kind)
        elif kind == "shm_whole":
            _shut_out(fd, "shm")  # a recovery copy's log index, rewritten whole in zeros (R854): a log index's lock bytes
        elif kind == "whole" and fd in whole_heads:
            _shut_out(fd, "head")  # a segment's main file rewritten whole (no evidence): its lock bytes are a main file's


def _holder_state(entries: list[tuple[int, str, int]]) -> str:
    """One probe of every kept main file, log and log index: ``held`` when any shows another process's lock, ``unknown`` when
    any could not be asked, ``none`` otherwise."""
    if os.name != "posix" or _flock_layout() is None:
        return HOLDER_UNKNOWN
    unknown = False
    for fd, _kind, _cap in entries:
        seen = _other_holder(fd)
        if seen:
            return HOLDER_HELD
        unknown = unknown or seen is None
    return HOLDER_UNKNOWN if unknown else HOLDER_NONE


def settle_other_holders(generation: int, *, bound_s: float | None = None) -> str:
    """R792 (3): while another process still holds the erased store, rewrite through this wipe's kept descriptors every
    :data:`_HOLDER_STEP_S`, for at most ``bound_s`` (default :data:`_HOLDER_BOUND_S`). R796 (row 331), the rule the uninstall
    watcher keeps too (#2292; that detached script cannot import this module, so its copy is pinned to this one by
    ``tests/test_holder_rule_shared_row331.py``): one more rewrite, under a bound of its own, ALWAYS follows, whatever was
    found, and a holder seen at any point makes the result ``held`` even when it has let go by the end (a store file that
    existed but could not be kept already makes it ``unknown``, :func:`finish_holder_check`). Never sleeps when none is seen, never signals the other process, never raises."""
    bound = _HOLDER_BOUND_S if bound_s is None else bound_s
    try:
        # A parked descriptor (a file the erase never writes: not the app's, or with a second name) is never asked about: another
        # program holding a file that is not the erased store's is no sign the erase is incomplete (Opus read, row 402).
        entries = [e for e in _HELD.get(generation, ()) if e[1] != "park"]
        state = _holder_state(entries)
        seen = state == HOLDER_HELD
        # R796, as the watcher keeps it: a probe that could not tell is never cleared by a later one that saw nothing (the file it
        # could not ask about may have been held by a program that let go since).
        ever_unknown = state == HOLDER_UNKNOWN
        if seen:
            deadline = time.monotonic() + bound
            while True:
                rescrub_held(close=False, generation=generation, deadline=deadline)
                if time.monotonic() >= deadline:
                    break
                time.sleep(_HOLDER_STEP_S)
                state = _holder_state(entries)
                ever_unknown = ever_unknown or state == HOLDER_UNKNOWN
                if state != HOLDER_HELD:
                    break
        # R796: always, whatever was found -- what a holder committed before it let go, or one no probe could see.
        rescrub_held(close=False, generation=generation, deadline=time.monotonic() + bound)
        state = _holder_state(entries)
        # R796: a holder seen at any point may have written behind the last rewrite before it let go: never "none".
        if seen or state == HOLDER_HELD:
            return HOLDER_HELD
        return HOLDER_UNKNOWN if ever_unknown or state == HOLDER_UNKNOWN else HOLDER_NONE
    except Exception:  # noqa: BLE001 - an erase result is never lost to its own bookkeeping
        return HOLDER_UNKNOWN


def rescrub_held(*, close: bool, generation: int | None = None, settle: bool = True, deadline: float | None = None) -> int:
    """Overwrite again, through the kept descriptors, the head of every unlinked main file and log index and the whole of
    every unlinked -wal and -journal; with ``close`` the descriptors are then let go. Only one wipe's with ``generation``,
    every wipe's without. A closing pass first goes on rewriting while another process still holds one of the files, within
    :data:`_HOLDER_BOUND_S` (R792: the hold is never let go while another holder is still seen inside the bound; ``settle``
    False skips that when the caller has just done it). Each file is rewritten up to its ``cap``; a ``deadline`` (a
    ``time.monotonic()`` value) stops a pass that runs past it. Returns how many were rewritten. Never raises: the wipe is done, this
    closes the window a late commit leaves."""
    if close and settle:
        gens = list(_HELD) if generation is None else [generation]
        for g in gens:
            if settle_other_holders(g) == HOLDER_HELD:
                # No path and no process id: the line says only what the erase could not finish (R734/R736).
                _LOG.warning("crypto-erase: another program still had the erased database open when its kept descriptors "
                             "were let go; the erase may be incomplete")
    done = 0
    # The lock is held for the whole rewrite, so a closing pass can never close a descriptor another pass is still writing
    # through (its number could already belong to an unrelated file). Never on a latency path: the wipe has returned.
    with _HELD_LOCK:
        gens = list(_HELD) if generation is None else [generation]
        taken = {g: len(_HELD.get(g, ())) for g in gens}
        held = [e for g in gens for e in _HELD.get(g, [])[: taken[g]]]
        # Security read B (row 332): the segment bodies among them, taken before a closing pass forgets them, so they stay held to
        # the disk reserve
        bodies = {fd for g in gens for fd in _WHOLE_HEADS.get(g, set())}
        gen_of = {e[0]: g for g in gens for e in _HELD.get(g, [])[: taken[g]]}
        if close:
            _forget_held(taken)
        done = _rewrite_held(held, close=close, deadline=deadline, bodies=bodies, gen_of=gen_of)
    return done


def _forget_held(taken: dict[int, int]) -> None:
    """Drop the first ``n`` entries of each generation a closing pass took (later appends stay), and an emptied generation."""
    for g, n in taken.items():
        kept = _HELD.get(g)
        if kept is None:
            continue
        del kept[:n]
        if not kept:
            _HELD.pop(g, None)
            _WHOLE_HEADS.pop(g, None)
            _HELD_SHORT.pop(g, None)
            _HELD_SHORT_SAID.pop(g, None)


def held_count(generation: int | None = None) -> int:
    """How many descriptors a late pass still has to let go (:func:`rescrub_held`, and :func:`rescrub_linked` for those behind the
    ``corpus`` link): one wipe's with ``generation``, every wipe's without."""
    if generation is not None:
        return len(_HELD.get(generation, ())) + len(_LINKED_HELD.get(generation, ()))
    return sum(len(v) for kept in (_HELD, _LINKED_HELD) for v in list(kept.values()))


def _rewrite_held(held: list[tuple[int, str, int]], *, close: bool, deadline: float | None = None,
                  bodies: set[int] | None = None, gen_of: dict[int, int] | None = None) -> int:
    done = 0
    # The salt-bearing heads first, as the watcher's rewrite_kept does: a long log must not use the whole bound before a main
    # file's first page is reached; a recovery copy's log index (no page data, no salt) last of all (security read, R854).
    for fd, kind, cap in sorted(held, key=lambda e: {"whole": 1, "shm_whole": 2}.get(e[1], 0)):
        try:
            if kind in ("keep", "park"):
                continue  # a descriptor kept only so that closing it never drops the pool's locks (R789): never written, let go below
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError  # not rewritten this pass; a closing pass still closes it below
            if kind in ("whole", "shm_whole"):
                # R797 (row 332): only what holds data, never a hole; a log holds copies of the salt page, so it is never held to the
                # disk reserve (a); a segment's body rewritten whole (no evidence) is data, held to it like any other (b). A recovery
                # copy's log index (R854) is rewritten whole in ZEROS: a random frame count grows a reader's mapped file. It holds no
                # page data and no salt, so it is held to the disk reserve like a body.
                w_done, w_total, w_stop = _rewrite_fd(fd, zeros=kind == "shm_whole", capped=fd in (bodies or ()) or kind == "shm_whole", limit=cap,
                                                      deadline=deadline)
                if w_stop == "deadline":
                    raise TimeoutError
                g = (gen_of or {}).get(fd, -1)
                if w_stop:
                    _note_partial(None, w_done, w_total, w_stop)
                    if not close:  # said in the report (_fold_held_shorts); a closing pass comes after it and only logs
                        _HELD_SHORT.setdefault(g, {})[fd] = (w_done, w_total)
                else:
                    _HELD_SHORT.get(g, {}).pop(fd, None)  # rewritten in full by this later pass
                    done += 1
                continue
            limit = min(os.fstat(fd).st_size, cap, _SQLCIPHER_PAGE1)
            os.lseek(fd, 0, os.SEEK_SET)
            written = 0
            while True:
                if written >= limit:
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError
                n = min(_CHUNK, limit - written)
                # A log index's head is zeroed, never randomised (see pass 1 of the erase): a random frame count grows the
                # mapped file of a connection that reads it.
                written += os.write(fd, bytes(n) if kind == "shm" else os.urandom(n))
            os.fsync(fd)
            done += 1
        except TimeoutError:
            pass  # the bound ended this pass; the result says whether a holder was still there
        except OSError:
            _LOG.warning("crypto-erase: a held file could not be rewritten again")
        finally:
            if close:
                with contextlib.suppress(OSError):
                    os.close(fd)
    return done


def _absent(exc: OSError) -> bool:
    """Whether a failed look at a path says it is not there (rather than that it could not be looked at). A link that loops
    holds nothing to overwrite and is no folder the erase could not check (``Path.exists`` said "not there" too)."""
    return isinstance(exc, (FileNotFoundError, NotADirectoryError)) or exc.errno == errno.ELOOP


def _kind(p: Path, unreached=None, at: _At | None = None) -> str:
    """What ``p`` is, never following a link: ``absent``, ``link`` (a junction too), ``dir``, ``file`` (regular), ``other`` (a FIFO,
    socket or device) or ``unreached``. R798: an entry that cannot be looked at (its folder can be listed but not searched, mode
    ``r--``) is ``unreached`` and handed to ``unreached``; it is never taken for a link, a file already handled or one that is not
    there. With ``at`` (row 387), looked at in the folder the walk holds a handle on (POSIX: no junctions there)."""
    try:
        st = os.lstat(p) if at is None else os.stat(at.name, dir_fd=at.dfd, follow_symlinks=False)
    except OSError as exc:
        if _absent(exc):
            return "absent"
        if unreached is not None:
            unreached(p)
        return "unreached"
    if stat.S_ISLNK(st.st_mode):
        return "link"
    if stat.S_ISDIR(st.st_mode) and at is not None:
        return "dir"
    if stat.S_ISDIR(st.st_mode):
        try:
            return "link" if os.path.isjunction(p) else "dir"  # a Windows junction, which os.walk would enter
        except OSError:
            return "link"
    return "file" if stat.S_ISREG(st.st_mode) else "other"


def _present(p: Path, unreached=None) -> bool:
    """Whether ``p`` is there, following a link (the store files step 1 reaches). One that cannot be looked at counts as there and
    is handed to ``unreached`` (R798): it is then reported as not overwritten, never passed over as missing."""
    try:
        os.stat(p)
        return True
    except OSError as exc:
        if _absent(exc):
            return False
        if unreached is not None:
            unreached(p)
        return True


def _real(db: Path) -> Path:
    try:
        return db.resolve() if db.is_symlink() else db
    except OSError:
        return db


#: The longest the erase waits to learn where a link of the anchor book leads (it may lead to a network drive that does not answer).
_BOOK_ANSWER_S = 2.0


def _link_text(link: Path) -> str | None:
    """Where ``link`` says it leads, as a full path, read from the link alone: nothing beyond it is looked at. None when it cannot be read."""
    try:
        text = os.readlink(link)
    except OSError:
        return None
    if os.name == "nt":  # Windows gives a full path its long form, which no other path here has
        text = "\\\\" + text[8:] if text.startswith("\\\\?\\UNC\\") else (
            text[4:] if text.startswith("\\\\?\\") and text[5:6] == ":" else text)  # a volume's own name has no other form
    return os.path.join(os.path.dirname(os.path.abspath(link)), text)


def _book_place(link: str) -> tuple[str, bool]:
    """Where ``link`` leads and whether something is there, for :func:`_in_time`. Its folder is listed too, so a drive that knows the name
    and then does not answer is found out here, not by the search for copies."""
    real = os.path.realpath(link)
    with contextlib.suppress(OSError):
        os.listdir(os.path.dirname(real))
    return real, os.path.lexists(real)


def _in_time(ask: Any) -> Any:
    """``ask()``'s answer, or None when it did not come within :data:`_BOOK_ANSWER_S` or failed. Asked on a thread of its own that is
    left behind when a drive does not answer, so the erase goes on without it."""
    return _all_in_time([ask])[0]


def _all_in_time(asks: list[Any]) -> list[Any]:
    """:func:`_in_time` for several questions at once, each on a thread of its own and all within the one wait, so that one drive that does
    not answer never hides what the others say."""
    got: dict[int, Any] = {}

    def _ask(i: int) -> None:
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            got[i] = asks[i]()

    askers = [threading.Thread(target=_ask, args=(i,), name="erase-anchor-book", daemon=True) for i in range(len(asks))]
    until = time.monotonic() + _BOOK_ANSWER_S
    for asker in askers:
        try:
            asker.start()
        except RuntimeError:  # no thread to be had: not looked at
            break
    for asker in askers:
        if asker.ident is not None:
            asker.join(max(0.0, until - time.monotonic()))
    return [got.get(i) for i in range(len(asks))]


def _key_files_lock() -> contextlib.AbstractContextManager:
    """The lock every key-file name change in this process takes (``src/custody/keyfile.py``); a no-op
    stand-in when that module cannot be imported, since an erase must never be blocked by bookkeeping."""
    try:
        from src.custody.keyfile import KEY_FILES_LOCK
    except Exception as exc:  # noqa: BLE001 - an erase must never be blocked by bookkeeping
        log_failure(_LOG, "could not take the key-file lock for the erase", exc, level=logging.WARNING)
        return contextlib.nullcontext()
    return KEY_FILES_LOCK


def _destroy_keys_folder(keys_dir: Path, track, keys_destroyed: list[str], unlisted=None, *, unreached=None) -> tuple[int, int]:
    """Step 2 and 2b of the quick erase in a ``keys`` folder that is the app's by its content (R806 (2)), ``(seen, wiped)``: the
    corpus signer's named key files, then everything else in it (the evidence key, a private copy in ``keys/.pending``), then the
    folder itself, so nothing can be added to it before the caller lets the key-file lock go. In shared scope, and for a ``keys``
    that holds anything the app did not write, :func:`_destroy_app_keys_in_foreign` is used instead: exact names only (R807 (3)).
    A function of its own with no handler, called inside the caller's ``with``: CPython 3.13 leaves a loop's back-edge outside the
    exception table of the block around it, so the loops live here (R163; tests/test_loop_heads_reach.py)."""
    hold = _KeysHold.open(keys_dir)  # row 380 (R810 (1)): the folder opened once, no-follow, and walked by its handle
    try:
        return _destroy_keys_held(keys_dir, track, keys_destroyed, unlisted, unreached, hold)
    finally:
        hold.close()


def _destroy_keys_held(keys_dir: Path, track, keys_destroyed: list[str], unlisted, unreached, hold: _KeysHold) -> tuple[int, int]:
    """The body of :func:`_destroy_keys_folder`, its loops in a frame with no handler around them (src/utils/interrupts.py)."""
    seen = wiped = 0
    for name in _KEY_FILES:
        s, overwritten, w = hold.track(track, keys_dir, name)
        seen += s
        wiped += w
        if s and overwritten:
            keys_destroyed.append(name)
    if hold.fd is not None:
        s, w = _keys_walk_fd(hold, hold.fd, keys_dir, track, unlisted, depth=0)
        seen += s
        wiped += w
        _rmtree_held(hold, keys_dir)
    elif _kind(keys_dir, unreached) == "dir":
        for root, dirs, names in os.walk(keys_dir, onerror=unlisted):  # no folder handles here (Windows): by path, as before
            dirs[:] = [d for d in dirs if _kind(Path(root, d), unreached) == "dir"]  # a link or a junction never entered
            for name in names:
                s, _overwritten, w = track(Path(root) / name, keyed=hold.verify)
                seen += s
                wiped += w
        _rmtree_by_path(keys_dir, top_may_be_mounted=True)
    return seen, wiped


class _KeysHold:
    """Row 380 / R841: the ``keys`` folder held by one no-follow handle for the key step (``fd``, None where folders cannot be
    held: Windows, or a folder that could not be opened, when the walk goes by path as before), and the verification that a key
    file with another name is this installation's own: every one of its names is in this folder or its ``.pending`` (the app links
    a private copy into place, so its own key has two names there for a moment). A name anywhere else cannot be shown to be this
    installation's (no copy of its public key is kept apart from the key file itself), so such a file is never written."""

    def __init__(self, fd: int | None) -> None:
        self.fd = fd

    @classmethod
    def open(cls, keys_dir: Path) -> _KeysHold:
        if os.open not in os.supports_dir_fd or os.name != "posix":
            return cls(None)
        try:
            pre = os.lstat(keys_dir)
            fd = os.open(keys_dir, _DIR_FLAGS)
        except OSError:
            return cls(None)
        st = os.fstat(fd)
        if not stat.S_ISDIR(pre.st_mode) or (st.st_dev, st.st_ino) != (pre.st_dev, pre.st_ino):
            _close_quietly(fd)  # swapped between the look and the open: never walked through this handle
            return cls(None)
        return cls(fd)

    def close(self) -> None:
        if self.fd is not None:
            _close_quietly(self.fd)
            self.fd = None

    def track(self, track, keys_dir: Path, name: str):
        if self.fd is None:
            return track(keys_dir / name, keyed=self.verify)
        return track(keys_dir / name, keyed=self.verify, at=_At(self.fd, name))

    def verify(self, st: os.stat_result) -> bool:
        """Whether every name of the file ``st`` describes is in the held folder or its ``.pending`` (never followed)."""
        if self.fd is None:
            return False  # nothing held to count the names in: unverified, never written on a guess
        ident = (st.st_dev, st.st_ino)
        found = _names_of(self.fd, ident)
        pfd, _err = _open_below(self.fd, (".pending",))
        if pfd is not None:
            try:
                found += _names_of(pfd, ident)
            finally:
                _close_quietly(pfd)
        return found >= 1 and found == st.st_nlink   # a count of 0 (unreadable, R810 (1)) is never reconciled


def _names_of(dfd: int, ident: tuple[int, int]) -> int:
    """How many entries of the folder held by ``dfd`` are the file ``ident`` (looked at no-follow). Never raises."""
    try:
        names = os.listdir(dfd)
    except OSError:
        return 0
    return len(kept(names, lambda n: _ident_at(dfd, n) == ident))


def _ident_at(dfd: int, name: str) -> tuple[int, int] | None:
    try:
        st = os.lstat(name, dir_fd=dfd)
    except OSError:
        return None
    return (st.st_dev, st.st_ino) if stat.S_ISREG(st.st_mode) else None


def _keys_walk_fd(hold: _KeysHold, dfd: int, folder: Path, track, unlisted, *, depth: int) -> tuple[int, int]:
    """Every file below the folder held by ``dfd``, by handle (row 380): files tracked through ``_At``, folders opened no-follow
    from their parent's handle (a link or a junction is never entered), a folder that cannot be listed handed to ``unlisted``."""
    seen = wiped = 0
    try:
        names = sorted(os.listdir(dfd))
    except OSError as exc:
        if unlisted is not None:
            unlisted(OSError(exc.errno, "", str(folder)))  # named by its path, never a handle number
        return seen, wiped
    for name in names:
        kind = _kind(folder / name, None, _At(dfd, name))
        if kind == "dir" and depth < 8:
            s, w = _keys_sub(hold, dfd, folder, name, track, unlisted, depth=depth)
        elif kind == "file":
            s, _o, w = track(folder / name, keyed=hold.verify, at=_At(dfd, name))
        else:
            if kind != "absent" and unlisted is not None:  # R810 (1): a link, a FIFO, a device: never written, said as could not check
                unlisted(OSError(errno.EINVAL, "not a regular file", str(folder / name)))
            continue
        seen += s
        wiped += w
    return seen, wiped


def _keys_sub(hold: _KeysHold, dfd: int, folder: Path, name: str, track, unlisted, *, depth: int) -> tuple[int, int]:
    sub, err = _open_below(dfd, (name,))
    if sub is None:
        if unlisted is not None and err is not None:
            unlisted(OSError(err.errno, "", str(folder / name)))  # by its path, as the walk by path names it
        return 0, 0
    try:
        return _keys_walk_fd(hold, sub, folder / name, track, unlisted, depth=depth + 1)
    finally:
        _close_quietly(sub)


def _rmtree_held(hold: _KeysHold, keys_dir: Path) -> None:
    """The keys folder removed once its files are gone, its entries through the held handle (never a path a link could redirect),
    then the folder's own name, only when it is still the folder held."""
    if hold.fd is None:
        return
    try:
        names = sorted(os.listdir(hold.fd))
    except OSError:
        names = []
    _unlink_held(hold.fd, names)
    with contextlib.suppress(OSError):
        now = os.lstat(keys_dir)
        held = os.fstat(hold.fd)
        if (now.st_dev, now.st_ino) == (held.st_dev, held.st_ino):
            os.rmdir(keys_dir)


def _unlink_held(dfd: int, names: list[str]) -> None:
    """Each entry of the folder held by ``dfd`` removed through it: a folder by :func:`_rmtree_at` (never across a drive), anything
    else unlinked (a link removed, never followed). Never raises."""
    for name in names:
        if _kind(Path(name), None, _At(dfd, name)) == "dir":
            _rmtree_at(dfd, name)
            continue
        with contextlib.suppress(OSError):
            os.unlink(name, dir_fd=dfd)


def _destroy_app_keys_in_foreign(keys_dir: Path, track, keys_destroyed: list[str], unlisted=None, unreached=None) -> tuple[int, int]:
    """R806 (2): step 2 for a ``keys`` folder that is not the app's by its content (it holds something the app did not write), and
    R807 (3): for every ``keys`` in shared scope (a folder the app does not own), where ``keys`` is a common name. Only
    the app's own key files go, by their exact names (``data_scope.APP_KEY_NAMES``), and the private copies in a real ``.pending``
    folder, by their one name shape; everything else is left byte for byte, and neither folder is removed unless that left it
    empty. A ``keys`` that is a link, a junction or not a folder is never entered: nothing in it is the app's to reach."""
    if _kind(keys_dir, unreached) != "dir":
        return 0, 0
    hold = _KeysHold.open(keys_dir)  # R841: a key file with another name is written only when verified to be this installation's
    try:
        return _app_keys_in_foreign(keys_dir, track, keys_destroyed, unlisted, unreached, hold)
    finally:
        hold.close()


def _app_keys_in_foreign(keys_dir: Path, track, keys_destroyed: list[str], unlisted, unreached, hold: _KeysHold) -> tuple[int, int]:
    """The body of :func:`_destroy_app_keys_in_foreign`, its loops in a frame with no handler around them."""
    from src.safety.data_scope import APP_KEY_NAMES, KEYS_PENDING, KEYS_PENDING_RE

    seen = wiped = 0
    for name in (*_KEY_FILES, *sorted(APP_KEY_NAMES - set(_KEY_FILES))):  # the corpus signer's pair first, as in the app's own folder
        p = keys_dir / name
        if _kind(p, unreached) != "file":
            continue  # a link or a folder under one of the app's names was not written by the app: left, never followed
        s, overwritten, w = track(p, keyed=hold.verify)
        seen += s
        wiped += w
        if s and overwritten and name in _KEY_FILES:
            keys_destroyed.append(name)
    pending = keys_dir / KEYS_PENDING
    if _kind(pending, unreached) == "dir":
        for e in _listing(pending, unlisted):
            p = Path(e.path)
            if re.fullmatch(KEYS_PENDING_RE, e.name) and _kind(p, unreached) == "file":
                s, _overwritten, w = track(p, keyed=hold.verify)
                seen += s
                wiped += w
        with contextlib.suppress(OSError):
            pending.rmdir()  # only when empty
    with contextlib.suppress(OSError):
        keys_dir.rmdir()  # only when empty: what is left in it is not the app's to remove
    return seen, wiped


def _drive_state(base: Path) -> str:
    """R809 / R812: ``unwatched`` (no drive was marked for this folder), ``ok`` (the marked drive is there with its own marker),
    ``absent`` (no folder there, or a folder with no marker file, such as an empty mount point, or another drive's marker:
    src/safety/data_volume.py probe) or ``unidentified`` (a folder whose marker file is there and cannot be read, or a question that
    could not be answered). Reads only; never makes anything. Neither of the last two lets the erase touch what is at its path."""
    try:
        from src.safety import data_volume

        if not data_volume.watched():
            return "unwatched"
        chosen = data_volume.configured_folder()
        if chosen is None or os.path.abspath(chosen) != os.path.abspath(base):
            return "unwatched"
        state = data_volume.probe().get("state")
        if state == "ok":
            return "ok"
        if state == "missing" and os.path.isdir(chosen) and os.path.lexists(os.path.join(chosen, data_volume.MARKER_NAME)):
            return "unidentified"
        return "absent"
    except Exception:  # noqa: BLE001 - not knowing whether the drive is there never lets the erase touch what is at its path
        return "unidentified"


def _drive_hold(base: Path, fds: list[int]) -> tuple[Path, tuple[int, int], int | None] | None:
    """R812 (c): the drive's identity when the probe found it: the resolved folder, its (device, inode) and, on POSIX, a read-only
    descriptor held on it (put in ``fds``, which this erase closes when it ends), so the identity compared later is the folder the
    probe saw, never an inode number reused by another. Windows has no directory descriptor and compares by stat alone. None:
    unreadable."""
    try:
        real = Path(os.path.realpath(base))
        fd: int | None = None
        if hasattr(os, "O_DIRECTORY"):
            fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
            fds.append(fd)
            st = os.fstat(fd)
        else:
            st = os.stat(real)
        return real, (st.st_dev, st.st_ino), fd
    except (OSError, ValueError):
        return None


def _drive_same(hold: tuple[Path, tuple[int, int], int | None] | None, want_id: str | None, *, marker: bool) -> bool:
    """R812 (c): the folder at the drive's path is still the one the probe found (the held descriptor's device and inode, which
    cannot be reused while it is held) and, when ``marker``, still carries the marked drive's id. Anything that cannot be read is
    a change: the erase then touches nothing more on the drive."""
    if hold is None:
        return False
    real, ident, fd = hold
    try:
        if fd is not None:
            held = os.fstat(fd)
            ident = (held.st_dev, held.st_ino)
        st = os.stat(real)
        if (st.st_dev, st.st_ino) != ident:
            return False
        # A drive's root folder has the same inode on every drive of one file-system type, so the file-system id is compared too
        # (on Linux it is taken from the volume's own id): where the held descriptor is there, the folder at the path must be on
        # the same file system as it. Where either cannot be read on this platform, the comparison above stands alone.
        if fd is not None and hasattr(os, "fstatvfs"):
            held_fsid, now_fsid = getattr(os.fstatvfs(fd), "f_fsid", None), getattr(os.statvfs(real), "f_fsid", None)
            if held_fsid is not None and now_fsid is not None and held_fsid != now_fsid:
                return False
        if marker:
            from src.safety import data_volume

            return want_id is not None and data_volume.read_marker_id(real) == want_id
        return True
    except (OSError, ValueError):
        return False


def _pin_drive(base: Path) -> int:
    """R812 (coordinator decision 1): every connection on a store on the drive is kept open for the rest of the process, never
    closed (src/database/drive_pin.py says why). Returns how many are kept. Never raises."""
    try:
        from src.database.drive_pin import pin_drive

        return pin_drive(base)
    except Exception:  # noqa: BLE001 - not known: said as kept
        return -1


def _off_drive_paths(paths: dict, base: Path) -> dict:
    """R809: the erase's paths with every store on the drive left out (the overrides' stores elsewhere stay)."""
    return {**paths, "lane_dbs": [], "custody_db": None, "anchors_db": None,
            "main_db": None if _under(paths["main_db"], base) else paths["main_db"],
            "store_dir": None if _under(paths["store_dir"], base) else paths["store_dir"]}


def _drive_anchor(base: Path) -> tuple[Path, int, bool] | None:
    """R809: a folder that stays on the data drive through the erase, with the drive's device id: the data folder's parent when it
    is on the same drive (the erase removes the folder itself), else the folder (it is the drive's mount point, which stays). Taken
    on the RESOLVED folder (os.path.realpath), so a data folder or a parent that is a link to the drive is followed to the drive and
    never stands for the disk the link is on. The third item says the anchor is the folder itself."""
    try:
        real = Path(os.path.realpath(base))
        dev = os.stat(real).st_dev
    except (OSError, ValueError):
        return None
    try:
        if os.stat(real.parent).st_dev == dev and real.parent != real:
            return real.parent, dev, False
    except OSError:
        pass
    return real, dev, True


def _drive_lost(anchor: tuple[Path, int, bool] | None) -> bool:
    """R809: the drive whose ``anchor`` was taken before the erase is gone, or another device is at its place, after it. An anchor
    that is the data folder itself and is gone was removed by the erase (a removable mount, a subvolume): not a lost drive."""
    if anchor is None:
        return False
    try:
        return os.lstat(anchor[0]).st_dev != anchor[1]
    except FileNotFoundError:
        return not anchor[2]
    except OSError:
        return True


def _under(p: Path | None, base: Path) -> bool:
    """``p`` is the data folder or inside it, by its spelling or by its resolved path (os.path.realpath, which reads only the links
    that are there and never makes anything): a store reached through a link into the drive, or a data folder that is a link, is
    inside it either way."""
    if p is None:
        return False
    pairs = [(os.path.abspath(p), os.path.abspath(base))]
    with contextlib.suppress(OSError, ValueError):
        pairs.append((os.path.realpath(p), os.path.realpath(base)))
        pairs.append((os.path.realpath(p), os.path.abspath(base)))
        pairs.append((os.path.abspath(p), os.path.realpath(base)))
    for a, b in pairs:
        if a == b or a.startswith(b.rstrip(os.sep) + os.sep):
            return True
    return False


def _app_keys_left(keys_dir: Path) -> list[str]:
    """The app's own key files and private copies still in ``keys`` after step 2 (as ``keys/<the app's own name>``: never a name
    of the operator's), and ``keys/.pending`` itself when it is a link or a junction, which is never entered."""
    from src.safety.data_scope import APP_KEY_NAMES, KEYS_PENDING, KEYS_PENDING_RE

    if _kind(keys_dir) != "dir":
        return []
    left = [f"keys/{n}" for n in sorted(APP_KEY_NAMES) if _kind(keys_dir / n) == "file"]
    pending = keys_dir / KEYS_PENDING
    kind = _kind(pending)
    if kind == "link":
        left.append(f"keys/{KEYS_PENDING}")
    elif kind == "dir":
        left += [f"keys/{KEYS_PENDING}/{e.name}" for e in _listing(pending)
                 if re.fullmatch(KEYS_PENDING_RE, e.name) and _kind(Path(e.path)) == "file"]
    return left


def _kept_in_keys(keys_dir: Path) -> int:
    """How many entries a foreign ``keys`` folder still holds that the app did not write (1 for a ``keys`` that is a link or not a
    folder: that entry itself). A count only: names are never read out (R806 (4)). One that cannot be listed counts 0: what it
    holds is not known, and the erase says "could not check" for it (R798), never "holds items the app did not create"."""
    from src.safety.data_scope import APP_KEY_NAMES, KEYS_PENDING, KEYS_PENDING_RE

    kind = _kind(keys_dir)
    if kind == "absent":
        return 0
    if kind != "dir":
        return 1
    try:
        entries = list(os.scandir(keys_dir))
    except OSError:
        return 0  # could not be listed (R798): said as "could not check" (unlisted_folders), never as a count
    n = 0
    for e in entries:
        if e.name == KEYS_PENDING:
            if _kind(Path(e.path)) != "dir":
                n += 1
            else:
                n += sum(1 for f in _listing(Path(e.path)) if not (re.fullmatch(KEYS_PENDING_RE, f.name) and _kind(Path(f.path)) == "file"))
        elif e.name not in APP_KEY_NAMES or _kind(Path(e.path)) != "file":
            n += 1
    return n


def _shred(path: Path, *, keyed: bool | Callable[[os.stat_result], bool], head_bytes: int | None = None, zeros: bool = False, unreached=None,
           at: _At | None = None, refused: bool = False, capped: bool = True,
           pin: tuple[int, int] | None = None) -> tuple[bool, bool | None, bool]:
    """Overwrite then unlink ``path``. Returns ``(seen, overwritten, unlinked)``:
    ``seen`` is whether the file existed, ``overwritten`` whether the destructive
    write actually completed, ``unlinked`` whether the directory entry was removed.
    These are reported separately -- a failed overwrite followed by a successful
    unlink is NOT destruction, it's just deletion, and callers must not conflate
    the two when claiming a salt page or key file was destroyed. A file that cannot be looked at counts as seen and is handed to
    ``unreached`` (R798): ``(True, False, ...)``, never "not there". With ``at`` (row 387), the file is looked at, written and
    unlinked in the folder the walk holds a handle on, never by its path. ``overwritten`` is ``None`` for a file :func:`_overwrite`
    did not write because another name holds it (R839): its name is still removed. With ``pin`` (row 602), a file at the name that
    is not the pinned one is neither written nor unlinked: :class:`_NotThePinned` reaches the caller."""
    if at is None and not _present(path, unreached):
        return (False, False, False)
    if at is not None and _kind(path, unreached, at) == "absent":
        return (False, False, False)
    overwritten = _overwrite(path, keyed=keyed, refused=refused, head_bytes=head_bytes, zeros=zeros, capped=capped, pin=pin) \
        if at is None else _overwrite(path, keyed=keyed, refused=refused, head_bytes=head_bytes, zeros=zeros, at=at, capped=capped,
                                      pin=pin)
    if pin is not None:
        # Row 602 (Opus read): the name is unlinked only while it still names the pinned file; a file renamed in after the pinned
        # write is neither unlinked nor counted (it is left to the full overwrite of any other file). What stays: the instant
        # between this check and the unlink, which no portable call closes.
        try:
            st_u = os.lstat(path) if at is None else os.stat(at.name, dir_fd=at.dfd, follow_symlinks=False)
            moved = (st_u.st_dev, st_u.st_ino) != tuple(pin)
        except FileNotFoundError:
            moved = False
        except OSError:
            moved = True
        if moved:
            raise _NotThePinned()
    try:  # R797 (d): a partial overwrite never holds the delete back
        if at is None:
            path.unlink()
        else:
            os.unlink(at.name, dir_fd=at.dfd)
        return (True, overwritten, True)
    except OSError:
        _LOG.warning("crypto-erase: could not unlink %s", _masked([str(path)])[0])
        return (True, overwritten, False)


def _lane_dbs(base: Path) -> list[Path]:
    """Every versioned-source lane file under ``base``, present or not.

    WHY THESE ARE NOT "ANYTHING ELSE UNDER THE DATA DIR". Step 6 of the erase overwrites
    and unlinks whatever remains, and its own comment states the premise it rests on:
    *"remaining files are small side files, so a full overwrite here is cheap and
    complete"*. Q719 = a exists precisely because a lane may reach 100 GB. Left to step
    6, a lane would be FULLY rewritten — turning an operation whose whole promise is
    "instant at any corpus size" into an hours-long one, and quietly replacing the
    CRYPTO-erase guarantee (destroy the salt, the body is unreadable) with a DATA-erase
    that has to finish to be worth anything. Nothing would have caught it: no test
    asserts that the erase is fast.

    So lanes join step 1's head-shred, where the salt page is. Resolved from the lane
    REGISTRY rather than from a glob, so a lane kind added later is covered the day it
    is added, and a stray ``*.db`` an operator dropped in the folder is not mistaken for
    one of ours.
    """
    from src.versioned.lanes import all_lanes

    return [base / spec.filename for spec in all_lanes()]


def _resolve(data_dir: Path | None) -> dict:
    """Resolve every wipe target. For the default store (``data_dir is None``) the
    real resolvers are used so nothing is hardcoded; an explicit dir (tests/tools)
    derives the same layout from that base."""
    from src.paths import data_dir_path, from_start

    if data_dir is not None:
        base = Path(data_dir)
        return {
            "base": base,
            "main_db": base / _MAIN_DB,
            "keys_dir": base / "keys",
            "store_dir": base,
            "custody_db": base / _CUSTODY_DB,
            "anchors_db": base / _ANCHORS_DB,
            "lane_dbs": _lane_dbs(base),
        }
    from src.api.unlock import main_db_path

    # R806 (1): the erase never makes anything in the folder it erases, so every target is NAMED here, never made: the data folder
    # where src.paths.data_dir would answer (data_dir_path: no mkdir, the same precedence), the keys folder inside it (src.custody.
    # signing._keys_dir makes it; a missing one is nothing to erase) and the columnar store where src.analytics.columnar._store_dir
    # puts it (its OO_COLUMNAR_DIR override, else the data folder). A second erase in this process, of a folder the first one
    # latched (R802), resolves the same way.
    base = data_dir_path()
    override = os.getenv("OO_COLUMNAR_DIR")
    store_dir = from_start(Path(override)) if override else base
    keys_dir = base / "keys"
    return {
        "base": base,
        "main_db": main_db_path(without_the_database_module=True),  # honors DATABASE_URL; None on a non-SQLite backend (row 388)
        "keys_dir": keys_dir,
        "store_dir": store_dir,
        "custody_db": base / _CUSTODY_DB,
        "anchors_db": base / _ANCHORS_DB,
        "lane_dbs": _lane_dbs(base),
    }


# The names the app gives a copy of one of its databases, kept beside it (row 29): a repair's salvage and damaged copies
# (src/database/repair.py), a rebuild's copy and the file it kept (src/database/rebuild.py, R702), an encryption's pre-encrypt snapshot and in-progress copy (src/database/encrypt_tool.py), and,
# in the data folder only, a retained pre-restore snapshot (src/backup/merge.py). Each with the side files the app gives it.
_STAMP = r"\d{8}T\d{6}Z"
_COPY_TAIL = r"(?:(?:\.partial)?(?:-wal|-shm|-journal)?|\.json)"
#: Row 1497: what encrypting one of these copies in place leaves when it is stopped (src/database/encrypt_tool.py encrypt_copy).
_COPY_STEP = rf"(?:\.(?:enc|replaced)-{_STAMP}(?:\.held)?)?"
_SQLITE_MAGIC = b"SQLite format 3\x00"


def _copy_patterns(folder: Path, base: Path, dbs: list[Path]) -> list[re.Pattern[str]]:
    pats = []
    for db in dbs:
        if db.parent != folder:
            continue
        stem, suffix = re.escape(db.stem), re.escape(db.suffix)
        pats.append(re.compile(rf"{stem}\.(?:salvage|damaged|rebuild|pre-rebuild)-{_STAMP}(?:-\d+)?{suffix}{_COPY_STEP}{_COPY_TAIL}"))
        pats.append(re.compile(rf"pre-encrypt-{_STAMP}-{re.escape(db.name)}{_COPY_STEP}{_COPY_TAIL}"))
        # row 1107: an encryption run's sidecar (``.held``) goes with its copy, so no name of the store is left behind
        pats.append(re.compile(rf"{re.escape(db.name)}\.(?:enc|replaced)-{_STAMP}(?:{_COPY_TAIL}|\.held)"))  # ``.replaced-``: row 1497
    if folder == base:
        pats.append(re.compile(rf"pre-restore-{_STAMP}\.db{_COPY_STEP}{_COPY_TAIL}"))
    return pats


def _listing(folder: Path, unlisted=None, dfd: int | None = None) -> list:
    """The top-level entries of ``folder``, or none when it cannot be listed. ``list`` closes the scan as it ends it. A folder that
    is not there holds nothing; one that is there but cannot be listed is handed to ``unlisted`` (R798), never passed over in
    silence. With ``dfd`` (row 387: the data folder's handle held from the probe), the folder listed is the one the handle is on,
    never the one its path leads to now; each entry still carries the path it is reported by."""
    try:
        if dfd is None:
            return list(os.scandir(folder))
        return [_Entry(name, str(folder / name)) for name in sorted(os.listdir(dfd))]
    except FileNotFoundError:
        return []
    except OSError as exc:
        if unlisted is not None:
            unlisted(OSError(exc.errno, "", str(folder)) if dfd is not None else exc)  # the folder by its path, never the handle's number
        return []


def _db_copies(folder: Path, base: Path, dbs: list[Path], unlisted=None, dfd: int | None = None) -> list[Path]:
    """The app's own copies of a database in ``folder``, by name; regular files only (a link is left to step 6). With ``dfd`` (the
    folder's handle, :func:`_copy_folder`), listed and looked at through it, so the folder listed is the folder written."""
    pats = _copy_patterns(folder, base, dbs)
    if not pats:
        return []
    out = []
    if dfd is not None:
        try:
            names = sorted(os.listdir(dfd))
        except NotImplementedError:
            return []
        except OSError as exc:
            if unlisted is not None:
                unlisted(OSError(exc.errno, "", str(folder)))  # the folder by its path, never the handle's number (Opus read)
            return []
        for name in names:
            if not any(p.fullmatch(name) for p in pats):
                continue
            try:
                if not stat.S_ISREG(os.lstat(name, dir_fd=dfd).st_mode):
                    continue
            except OSError:
                continue
            out.append(folder / name)
        return out
    for entry in _listing(folder, unlisted):
        if not any(p.fullmatch(entry.name) for p in pats):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        out.append(Path(entry.path))
    return out


def migration_copy_sentence(report: dict) -> str:
    """Row 1623: the sentence naming each folder where a copy ``migrate-countries`` made is still there, or "". A character that does
    not print (a folder may have any name) is written as an escape."""
    left = ["".join(c if c.isprintable() else ascii(c)[1:-1] for c in p) for p in report.get("migration_copy_left") or []]
    return f"{_MIGRATION_COPY_SENTENCE} " + ", ".join(f'"{p}"' for p in left) + "." if left else ""


class _KeptFolder(NamedTuple):
    """Row 1623: a folder the migration made for its copy, held open where the platform can, with the ``backups`` it is in."""

    path: Path
    dfd: int | None
    up: int | None
    ident: tuple[int, int]


def _kept_copies(folder: Path, stems: set[str], dfd: int | None, unlisted, taken: set[tuple[int, int]], far: dict[str, bool]) -> list[tuple[_KeptFolder, list[Path]]]:
    """Row 1623 (R1236): the copies of the library ``migrate-countries`` kept below ``folder`` (data_scope.kept_copies, which never waits
    for a drive), each with its folder. One behind a link or on another drive is never entered: its real place goes to ``far``, with
    whether that is another drive. ``taken``:
    the folders found already, by identity (one folder under two spellings is taken once). The caller closes the handles
    (:func:`_kept_done`). Never raises."""
    from src.safety.data_scope import KEPT_COPY_PARENT, kept_copies

    found, unseen = kept_copies(folder, stems)
    for place in unseen:
        unlisted(OSError(errno.ETIMEDOUT, "", place))
    far.update((c.real, c.other_drive) for c in found if not c.direct)
    out: list[tuple[_KeptFolder, list[Path]]] = []
    for sub in dict.fromkeys((folder / c.name).parent for c in found if c.direct):
        files = [folder / c.name for c in found if c.direct and (folder / c.name).parent == sub]
        up = sfd = None
        if dfd is not None:
            up, _err = _open_below(dfd, (KEPT_COPY_PARENT,))
            sfd = _open_below(up, (sub.name,))[0] if up is not None else None
        held = sfd is not None if dfd is not None else _kind(sub.parent) == _kind(sub) == "dir"
        try:
            st = os.fstat(sfd) if sfd is not None else os.lstat(sub)
        except OSError:
            held, st = False, None
        if not held or st is None or (st.st_dev, st.st_ino) in taken:
            if not held:
                unlisted(OSError(errno.EIO, "", str(sub)))  # another drive mounted there, or it changed since the look
                far.update((c.real, True) for c in found if folder / c.name in files)
            for fd in (up, sfd):
                if fd is not None:
                    _close_quietly(fd)
            continue
        _kept_one_name(files, sfd)
        out.append((_KeptFolder(sub, sfd, up, (st.st_dev, st.st_ino)), files))
    return out


def _kept_one_name(files: list[Path], dfd: int | None) -> None:
    """A stop between the copy's final name and the removal of its ``.partial`` one leaves one file under both: the second name goes,
    or the copy would be refused as a file with another name."""
    for p in [f for f in files if f.name.endswith(".partial")]:
        whole = p.with_name(p.name.removesuffix(".partial"))
        try:
            a, b = (os.lstat(w, **kw) for w, kw in (_at(p, dfd), _at(whole, dfd)))
        except OSError:
            continue
        if (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino) and a.st_ino and _unlink_same(p, (a.st_dev, a.st_ino), dfd):
            files.remove(p)


def _kept_done(folders: list[_KeptFolder]) -> None:
    """The migration's folders, and the ``backups`` they were in, removed when nothing is left in them, and their handles closed."""
    for f in folders:
        with contextlib.suppress(OSError):
            os.rmdir(f.path.name if f.up is not None else f.path, dir_fd=f.up)
        if f.dfd is not None:
            _close_quietly(f.dfd)
    for up in {f.up for f in folders if f.up is not None}:
        _close_quietly(up)
    for top in {f.path.parent for f in folders}:
        with contextlib.suppress(OSError):
            os.rmdir(top)


#: R826: the one folder the split corpus writes in the data folder, and the only names in it that are the app's: a segment
#: ``seg-<n>.db`` (n from 1, at most four digits) and its log, journal and index. Anything else there is not the app's.
CORPUS_DIR = "corpus"
_SEGMENT_RE = re.compile(r"^(seg-[1-9][0-9]{0,3})\.db(-wal|-shm|-journal)?\Z")  # \Z: "seg-1.db\n" is never a segment's name
#: R854: the one folder inside ``corpus`` where a torn segment's recovery copy is made (``<data>/corpus/recovery``), and the only
#: names in it that are the app's: a copy ``seg-<n>.check.db``, its rollback journal, and the ``-wal``/``-shm`` pair a crash can leave
#: (opening a copy whose journal holds a crafted WAL header creates them before the copy is refused; lane S, 4d). A copy of a plaintext segment is
#: plaintext, and nothing names a copy in the at-rest record, so the sweep handles each one as a segment WITHOUT evidence: its
#: page 1 in the key-material pass (never capped, R797), then the whole file rewritten (R815/R820: neither the name nor the
#: folder is evidence, R823). Anything else in the folder is not the app's: left, counted, never named (R806).
RECOVERY_DIR = "recovery"
_RECOVERY_RE = re.compile(r"^(seg-[1-9][0-9]{0,3})\.check\.db(-journal|-wal|-shm)?\Z")


def _corpus_open(base: Path, generation: int, named_by: list[bytes] | None = None, records: list[bytes] | None = None) -> dict:
    """R826 / R797, the key-material pass: the folder ``<data>/corpus`` opened no-follow (a link or anything but a folder at its name
    is never entered: a file at the name is one foreign item, a link goes to :func:`_corpus_behind_link`), each of its segment files opened no-follow through that handle
    (R783), a regular file with one name only, kept with this wipe's descriptors (R789: never closed here), its identity and first
    16 bytes read, then its page 1 destroyed at once (a -shm head zeroed). Logs wait for the record (the coordinator's order).
    Anything else in the folder is counted, never named, never touched. ``named_by`` (app-only scope, R711: a broad data folder
    such as a home folder, where a ``corpus/seg-1.db`` may be another tool's): the records' bytes, read before any write, and only a
    segment one of them names by identity and MAC (with its log, journal and index) is the app's; any other is left untouched and
    counted as not the app's. ``records`` (both scopes, R839 as amended by R840): the same bytes, so a segment file with another name
    is written only when one of them names it (its log, journal and index never are: refused as before). Never raises."""
    from src.database.at_rest_state import SEGMENT_PREFIX, record_names_identity

    out: dict = {"state": "absent", "dfd": None, "files": [], "foreign": 0, "left": 0, "generation": generation}
    named: set[str] = set()
    folder = base / CORPUS_DIR
    try:
        st = os.lstat(folder)
    except FileNotFoundError:
        return out
    except OSError:
        out["state"] = "unreached"
        return out
    if _kind(folder) == "link":
        # Row 1532; row 1613: nothing there is looked at now. The drive it leads to may not answer, and the library's first page and the
        # keys do not wait for it: :func:`_linked_corpus` looks once they are gone.
        out.update(state="linked", foreign=1, linked=True, raws=list(records or ()))
        return out
    if not stat.S_ISDIR(st.st_mode):
        out.update(state="foreign", foreign=1)  # a file at the name: never written, left
        return out
    if os.open not in os.supports_dir_fd or os.name != "posix":
        # Windows: steps 5b and 6 rewrite the folder's every byte by path, as before; but a folder that holds anything that is not
        # a segment is kept and never walked (R826, security reads row 402), its segments then said as left, never as destroyed.
        out["state"] = "by_path"
        try:
            names = os.listdir(folder)
        except OSError:
            out["state"] = "unreached"
            return out
        foreign = sum(1 for n in names if _SEGMENT_RE.match(n) is None and n != RECOVERY_DIR and _leftover_match(n) is None)
        app_files = len(names) - foreign - (RECOVERY_DIR in names)
        if RECOVERY_DIR in names:
            # R854: the recovery copies' folder, looked at by path here as the rest is; a link or a file at its name is foreign
            try:
                if _kind(folder / RECOVERY_DIR) == "dir":   # a junction is a link here (security reads, R854)
                    inner = os.listdir(folder / RECOVERY_DIR)
                    copies = sum(1 for n in inner if _RECOVERY_RE.match(n) is not None)
                    foreign += len(inner) - copies
                    app_files += copies
                else:
                    foreign += 1
            except OSError:
                out["state"] = "unreached"
                return out
        if foreign or named_by is not None:
            # App-only scope (R711): the corpus folder is not one the walks reach, and no record can be checked by handle here,
            # so its segments are said as left, never passed over in silence (security reads, row 402).
            out.update(foreign=foreign, left=app_files)
        return out
    try:
        dfd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        out["state"] = "unreached"
        return out
    try:
        fst = os.fstat(dfd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            os.close(dfd)
            out.update(state="foreign", foreign=1)  # swapped between the look and the open
            return out
        names = sorted(os.listdir(dfd))
    except (OSError, NotImplementedError):
        with contextlib.suppress(OSError):
            os.close(dfd)
        out["state"] = "unreached"
        return out
    out.update(state="open", dfd=dfd)
    leftovers: list[str] = []
    for name in names:
        if name == RECOVERY_DIR:
            continue  # R854: walked after the segments (below), so an app-only scope knows which segments are the app's first
        m = _SEGMENT_RE.match(name)
        if m is None:
            if _leftover_match(name) is not None:
                leftovers.append(name)  # row 537: walked after the segments, as the recovery copies are
            else:
                out["foreign"] += 1
            continue
        suffix = m.group(2) or ""
        kind = "head" if suffix == "" else ("shm" if suffix == "-shm" else "whole")
        try:
            pre = os.lstat(name, dir_fd=dfd)
        except FileNotFoundError:
            continue
        except OSError:
            pre = None
        if pre is None or not stat.S_ISREG(pre.st_mode):
            out["left"] += 1  # a link, a device, a FIFO at a segment's name: never opened (security reads, row 402), never written
            continue
        try:
            fd = os.open(name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                             | getattr(os, "O_BINARY", 0),
                         dir_fd=dfd)
        except FileNotFoundError:
            continue
        except OSError:
            out["left"] += 1  # a link at a segment's name (never followed) or a file that cannot be opened: never said as destroyed
            continue
        try:
            fs = os.fstat(fd)
        except OSError:
            fs = None
        # R840: a segment with another name is the app's only when a record names this very file, read through this descriptor
        linked_ok = fs is not None and stat.S_ISREG(fs.st_mode) and fs.st_nlink > 1 and kind == "head" and _named_by_record(
            fd, (fs.st_dev, fs.st_ino), list(records or ()), SEGMENT_PREFIX + m.group(1))
        if linked_ok and fs is not None:
            _note_link(fs, keyed=True)
        if fs is None or not stat.S_ISREG(fs.st_mode) or fs.st_nlink != 1 and not linked_ok:
            _note_link(fs, refused=True)  # R840: may be the app's corpus data, not positively known
            # Another name holds it (writing would reach that file), or not a regular file: never written, kept (a regular file may
            # be one this process's pool has open: closing would drop its locks, R789), let go by the late pass.
            if fs is not None and stat.S_ISREG(fs.st_mode):
                _HELD.setdefault(generation, []).append((fd, "park", 0))
            else:
                os.close(fd)
            out["left"] += 1
            continue
        head = b""
        if named_by is not None:
            # App-only scope: the segment is the app's only when a record names this very file; its other files follow its head
            # (sorted, ``seg-<n>.db`` comes before its own ``-shm``/``-wal``/``-journal``). Anything else is never written.
            if kind == "head":
                try:
                    head = _read_at(fd, len(_SQLITE_MAGIC), 0)
                except OSError:
                    head = b""
                if any(record_names_identity(raw, (fs.st_dev, fs.st_ino), head, name=SEGMENT_PREFIX + m.group(1))
                       for raw in named_by):
                    named.add(m.group(1))
            if m.group(1) not in named:
                _HELD.setdefault(generation, []).append((fd, "park", 0))  # never closed here (R789), never written, never probed
                out["foreign"] += 1
                continue
        _HELD.setdefault(generation, []).append((fd, kind, fs.st_size + _HELD_GROWTH))
        head_ok = True
        if kind != "whole":
            try:
                head = (head or _read_at(fd, len(_SQLITE_MAGIC), 0)) if kind == "head" else b""
                n = min(fs.st_size, _SQLCIPHER_PAGE1)
                if n:
                    head_ok = _write_at(fd, bytes(n) if kind == "shm" else os.urandom(n), 0) == n
                os.fsync(fd)
            except OSError:
                head_ok = False
        out["files"].append({"name": name, "seg": m.group(1), "fd": fd, "kind": kind, "ident": (fs.st_dev, fs.st_ino),
                             "head16": head, "head_ok": head_ok})
    if leftovers:
        _leftover_open(out, dfd, generation, leftovers, named if named_by is not None else None)
    if RECOVERY_DIR in names:
        _recovery_open(out, dfd, generation, named if named_by is not None else None)
    return out


def _corpus_behind_link(folder: Path, generation: int, raws: list[bytes]) -> dict:
    """Row 1532 (R1199), run by :func:`_linked_corpus`: ``<data>/corpus`` is a link (a Windows junction to another drive: the app opens its
    library parts through one). The link is kept and so is everything in the folder it leads to, except the files that are this
    library's POSITIVELY: a part ``seg-<n>.db`` that one of the at-rest records (``raws``, read before any write) names by its own
    identity and MAC, and, beside such a part only, its log, journal and index, and the files its rewrite or its recovery leaves by
    their exact names. The folder is listed, never walked. Each file is opened by its real path, never through a link, judged and
    written through that one descriptor: page 1 here (the records are gone by then, their bytes are ``raws``); the rest as any part's (:func:`_corpus_logs`,
    :func:`_corpus_settle`). A file with a part's name that no record names is never opened to write: counted as ``left``. Anything
    else there is not counted: it is not the data folder's. The link is one foreign item, so the data folder is kept with it, and the
    report names it (``mounts_left``) and is never a clean one. A target that cannot be listed is ``unreached``. Never raises."""
    out: dict = {"state": "linked", "dfd": None, "files": [], "foreign": 1, "left": 0, "generation": generation, "linked": True}
    try:
        target = Path(os.path.realpath(folder, strict=True))
        if not stat.S_ISDIR(os.stat(target).st_mode):
            return out  # a link to a file: no part is there
        names = sorted(os.listdir(target))
        _moving()  # row 1613: the drive answered
    except (OSError, ValueError):
        out["state"] = "unreached"  # a drive that is away, or not readable: the parts may be there
        return out
    named: set[str] = set()
    todo: list[tuple[Path, str, str, bool]] = []  # (path, segment, kind, whether a rewrite's or a recovery's file)
    for name in names:
        m = _SEGMENT_RE.match(name)
        if m is not None and not m.group(2):
            if _linked_take(target / name, out, "head", m.group(1), raws):
                named.add(m.group(1))
        elif m is not None:
            todo.append((target / name, m.group(1), "shm" if m.group(2) == "-shm" else "whole", False))
        elif (hit := _leftover_match(name)) is not None:
            todo.append((target / name, hit[1], "whole" if name.endswith("-journal") else "head", True))
    if RECOVERY_DIR in names and _kind(target / RECOVERY_DIR) == "dir":
        try:
            for name in sorted(os.listdir(target / RECOVERY_DIR)):
                m = _RECOVERY_RE.match(name)
                if m is not None:
                    todo.append((target / RECOVERY_DIR / name, m.group(1), "whole" if m.group(2) else "head", True))
        except OSError:
            out["left"] += 1  # there, but not looked at
    elif RECOVERY_DIR in names:
        out["left"] += 1  # a link or a file at the name: not followed, and said
    for path, seg, kind, extra in todo:
        if seg not in named:
            out["left"] += 1  # beside no part a record names: never written
            continue
        _linked_take(path, out, kind, seg, None, extra=extra)
    return out


def _linked_corpus(folder: Path, sweep: dict) -> dict:
    """Row 1613, once the keys and the passphrase are gone: the look behind the ``corpus`` link that :func:`_corpus_open` put off, the
    first pages and the logs there (row 1532), on a helper the erase waits for only while the drive gets on (:func:`_behind_link`). The
    sweep with what it found, or :func:`_linked_unreached`."""
    generation = sweep["generation"]

    def _look() -> dict:
        found = _corpus_behind_link(folder, generation, sweep["raws"])
        _corpus_logs(found)
        return found

    done, found = _behind_link(_look)
    return found if done else _linked_unreached(sweep)


def _linked_unreached(sweep: dict) -> dict:
    """Row 1613: the ``corpus`` link's drive did not answer, or stopped answering: the folder is said as not reached, whatever was done
    there before, and no later step of this erase, nor its late pass, asks about a file there."""
    generation = sweep["generation"]
    _LINKED_HELD.pop(generation, None)
    _RETRY_LINKED.pop(generation, None)
    return {"state": "unreached", "dfd": None, "files": [], "foreign": 1, "left": 0, "generation": generation, "linked": True}


def _hold_linked(generation: int, entry: tuple[int, str, int]) -> None:
    """A descriptor on a file behind the ``corpus`` link, kept as this wipe's others are (R789) but apart from them (row 1613)."""
    _moving()  # before it is kept: the erase may have gone on while this file was opened or judged
    _LINKED_HELD.setdefault(generation, []).append(entry)


def _linked_take(path: Path, out: dict, kind: str, seg: str, raws: list[bytes] | None, *, extra: bool = False) -> bool:
    """Row 1532: one file behind the ``corpus`` link, opened no-follow, and written (its first page, or a log index's head in zeros)
    only when it is a regular file that a record in ``raws`` names (a part), or, with ``raws`` None (a file beside a named part), that
    has one name only. Its descriptor is kept as any part's (R789; on Windows closed right before its name goes). Any other is
    counted ``left``."""
    from src.database.at_rest_state import SEGMENT_PREFIX

    _moving()
    try:
        if _kind(path) != "file":  # Windows has no O_NOFOLLOW: a link or a junction at the name is never opened
            raise OSError(errno.ELOOP, "not a plain file")
        pre = os.lstat(path)
        _moving()
        fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                           | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return False
    except OSError:
        out["left"] += 1
        return False
    generation = out["generation"]
    posix = os.name == "posix"
    fs: os.stat_result | None = None
    head = b""
    ours = False
    with contextlib.suppress(OSError):
        fs = os.fstat(fd)
        ident = (fs.st_dev, fs.st_ino)
        same = stat.S_ISREG(fs.st_mode) and ident == (pre.st_dev, pre.st_ino) and bool(fs.st_ino)
        ours = same and (_named_by_record(fd, ident, raws, SEGMENT_PREFIX + seg) if raws is not None else fs.st_nlink == 1)
        if ours and raws is not None:
            head = _read_at(fd, len(_SQLITE_MAGIC), 0)
    if fs is None or not ours:
        _note_link(fs, refused=True)  # R840: a no-op for a file with one name
        if posix and fs is not None and stat.S_ISREG(fs.st_mode):
            _hold_linked(generation, (fd, "park", 0))
        else:
            os.close(fd)
        out["left"] += 1
        return False
    zeros = extra and path.name.endswith("-shm")
    if posix:
        _hold_linked(generation, (fd, "shm_whole" if zeros else kind, fs.st_size + _HELD_GROWTH))
    head_ok = kind == "whole" or _linked_first_page(fd, fs.st_size, zeros=kind == "shm")
    if fs.st_nlink > 1:
        _note_link(fs, keyed=head_ok, refused=not head_ok)  # said as written only once it is
    rel = f"{RECOVERY_DIR}/{path.name}" if path.parent.name == RECOVERY_DIR and _RECOVERY_RE.match(path.name) else path.name
    f = {"name": path.name, "rel": rel, "seg": seg if not extra else f"beside:{seg}", "fd": fd, "kind": kind, "ident": ident,
         "head16": head, "head_ok": head_ok, "path": path, "zeros": zeros}
    if extra:
        f["copy" if rel != path.name else "leftover"] = True
    out["files"].append(f)
    return True


def _linked_first_page(fd: int, size: int, *, zeros: bool = False) -> bool:
    """The first page through a kept descriptor, random or in zeros, then synced; whether all of it was written. Never raises, but for
    :class:`_GivenUp`."""
    _moving()
    try:
        n = min(size, _SQLCIPHER_PAGE1)
        ok = _write_at(fd, bytes(n) if zeros else os.urandom(n), 0) == n if n else True
        os.fsync(fd)
        return ok
    except OSError:
        return False


#: Row 1532 (Windows): per erase, the files behind the ``corpus`` link whose names a handle kept: ``(path, identity, kind)``.
_RETRY_LINKED: dict[int, list[tuple[Path, tuple[int, int, int | None], str]]] = {}

#: Row 1613: per erase, the kept descriptors on files behind the ``corpus`` link, as :data:`_HELD` holds the others (kind ``body``: a
#: part's file rewritten whole and held to the disk reserve). Apart from them, so that no pass over those ever waits for that drive.
_LINKED_HELD: dict[int, list[tuple[int, str, int]]] = {}


def _linked_unlink(f: dict, generation: int) -> bool:
    """Row 1532: the name of one file behind the ``corpus`` link, while it still holds the file judged. On Windows its descriptor is
    closed first, and a name another handle still keeps is recorded for :func:`retry_names_left`."""
    _moving()
    born = _retry_ident(f["path"])
    _moving()
    if not f.get("closed"):
        f["closed"] = True
        _let_go(f["fd"])
    if _unlink_same(f["path"], f["ident"]):
        return True
    _moving()
    if born is not None and born[:2] == f["ident"] and _open_names_stay():
        _RETRY_LINKED.setdefault(generation, []).append((f["path"], born, f["kind"]))
    return False


def rescrub_linked(generation: int, *, close: bool) -> None:
    """Row 1613: what :func:`rescrub_held` does for the erase's other files, for those behind the ``corpus`` link: each written once more
    through its kept descriptor, for what a transaction already under way put back; and, with ``close`` (the pool is closed), the names a
    handle kept removed on Windows (row 1532) and the descriptors let go. On a helper, never waited for beyond its limits: a drive that
    stopped answering is not asked again. Never raises."""
    held = list(_LINKED_HELD.get(generation, ()))
    left = _RETRY_LINKED.pop(generation, []) if close else []
    if close:
        _LINKED_HELD.pop(generation, None)
    if (held or left) and not _behind_link(lambda: _rescrub_linked_now(held, left, close))[0]:
        _LINKED_HELD.pop(generation, None)


def _rescrub_linked_now(held: list[tuple[int, str, int]], left: list[tuple[Path, tuple[int, int, int | None], str]], close: bool) -> None:
    """:func:`rescrub_linked`'s work, on its helper. A recorded name's file has its first page (or its whole log) written once more, then
    the name removed; only while it holds the very file recorded."""
    for fd, kind, cap in sorted(held, key=lambda e: e[1] not in ("head", "shm")):  # first pages before any long rewrite
        if kind in ("head", "shm"):
            with contextlib.suppress(OSError):
                _linked_first_page(fd, min(os.fstat(fd).st_size, cap), zeros=kind == "shm")
        elif kind not in ("keep", "park"):
            _rewrite_fd(fd, zeros=kind == "shm_whole", capped=kind != "whole", limit=cap)
    for path, ident, kind in left:
        _moving()
        with contextlib.suppress(OSError, _NotThePinned):
            if not _open_names_stay() or _kind(path) != "file" or _retry_ident(path) != ident:
                continue
            _moving()
            _overwrite(path, keyed=True, head_bytes=None if kind == "whole" else _SQLCIPHER_PAGE1, zeros=kind == "shm",
                       capped=False, pin=ident[:2])
            _unlink_same(path, ident[:2])
    for fd, _, _ in held if close else ():
        _moving()
        with contextlib.suppress(OSError):
            os.close(fd)


def _leftover_match(name: str) -> tuple[str, str] | None:
    """Row 537 (R871/R872): ``(kind, segment)`` when ``name`` is a file a segment's rewrite leaves beside it in the corpus folder,
    by the one definition of those names (``segment_open.LEFTOVER_PATTERNS``): ``("rewrite", "seg-<n>")`` for a rewrite in
    progress or its rollback journal, and ``("retired", "seg-<n>")`` for a retired segment, possibly partly overwritten already;
    else None. Either may hold PLAINTEXT pages (a retired segment of an encrypt, a rewrite of a decrypt), so neither is ever
    head-only: each is rewritten whole."""
    from src.database.segment_open import LEFTOVER_PATTERNS, REWRITE_RE

    for rx in LEFTOVER_PATTERNS:
        m = rx.match(name)
        if m is not None:
            # any leftover but a rewrite in progress is taken as a retired one: possibly plaintext, rewritten whole either way
            return ("rewrite" if rx is REWRITE_RE else "retired"), m.group(1)[: -len(".db")]
    return None


def _leftover_open(out: dict, dfd: int, generation: int, names: list[str], named: set[str] | None) -> None:
    """Row 537 (R871/R872), in the key-material pass: each file a segment's rewrite left in the corpus folder
    (``seg-<n>.db.rw-<hex>`` and its ``-journal``, ``seg-<n>.db.old-<hex>``), opened no-follow through the folder's handle, a
    regular file with one name only (a second name is never written: left), kept with this wipe's descriptors (R789), its page 1
    destroyed at once. No record names such a file, and a retired one may be plaintext, so each is a segment file WITHOUT
    evidence: :func:`_corpus_settle` rewrites it whole and it is said "overwritten" (R815/R820: neither its name nor the folder is
    evidence, R823). ``named`` (app-only scope, R711): a leftover is the app's only beside a segment a record named; else it is
    counted, never written. Never raises."""
    for name in names:
        hit = _leftover_match(name)
        if hit is None:
            out["foreign"] += 1
            continue
        tag, seg = hit
        kind = "whole" if name.endswith("-journal") else "head"
        try:
            pre = os.lstat(name, dir_fd=dfd)
        except FileNotFoundError:
            continue
        except OSError:
            pre = None
        if pre is None or not stat.S_ISREG(pre.st_mode):
            out["left"] += 1  # a link, a device, a FIFO at a leftover's name: never opened, never written
            continue
        try:
            fd = os.open(name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                             | getattr(os, "O_BINARY", 0),
                         dir_fd=dfd)
        except FileNotFoundError:
            continue
        except OSError:
            out["left"] += 1
            continue
        try:
            fs = os.fstat(fd)
        except OSError:
            fs = None
        if fs is None or not stat.S_ISREG(fs.st_mode) or fs.st_nlink != 1:
            # Another name holds it (writing would reach that file; no record names a leftover, so it is never the app's by
            # evidence, R840), or not a regular file: never written, kept (R789), let go by the late pass.
            _note_link(fs, refused=True)  # R840: may be the app's corpus data, not positively known (as a segment's, above)
            if fs is not None and stat.S_ISREG(fs.st_mode):
                _HELD.setdefault(generation, []).append((fd, "park", 0))
            else:
                os.close(fd)
            out["left"] += 1
            continue
        if named is not None and seg not in named:
            _HELD.setdefault(generation, []).append((fd, "park", 0))  # app-only scope: beside no segment a record named
            out["foreign"] += 1
            continue
        _HELD.setdefault(generation, []).append((fd, kind, fs.st_size + _HELD_GROWTH))
        head_ok = True
        if kind == "head":
            try:
                n = min(fs.st_size, _SQLCIPHER_PAGE1)
                if n:
                    head_ok = _write_at(fd, os.urandom(n), 0) == n
                os.fsync(fd)
            except OSError:
                head_ok = False
        out["files"].append({"name": name, "seg": f"{tag}:{seg}", "fd": fd, "kind": kind, "ident": (fs.st_dev, fs.st_ino),
                             "head16": b"", "head_ok": head_ok, "leftover": tag})


def _recovery_open(out: dict, dfd: int, generation: int, named: set[str] | None) -> None:
    """R854, in the key-material pass: ``corpus/recovery`` opened no-follow through the corpus folder's handle (anything but a
    folder at its name is never followed: one foreign item), each copy opened no-follow through that handle, a regular file with
    one name only (a second name is never written: left), kept with this wipe's descriptors (R789), and its page 1 destroyed at
    once. Each is added to ``out["files"]`` as a segment file of its own (``seg`` = ``recovery:seg-<n>``, which no record entry
    names, so it never has evidence and :func:`_corpus_settle` rewrites it whole). ``named`` (app-only scope, R711): a copy is the
    app's only beside a segment a record named. Anything else in the folder is counted, never named, never touched. Never raises."""
    try:
        st = os.lstat(RECOVERY_DIR, dir_fd=dfd)
    except FileNotFoundError:
        return
    except OSError:
        out["left"] += 1  # there, but not looked at: never said as clean
        return
    if not stat.S_ISDIR(st.st_mode):
        out["foreign"] += 1  # a link or a file at the folder's name: never followed, never written, left
        return
    try:
        rfd = os.open(RECOVERY_DIR, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)
    except OSError:
        out["left"] += 1
        return
    try:
        rst = os.fstat(rfd)
        if (rst.st_dev, rst.st_ino) != (st.st_dev, st.st_ino):
            os.close(rfd)
            out["foreign"] += 1  # swapped between the look and the open
            return
        names = sorted(os.listdir(rfd))
        # R711: in app-only scope the folder is the app's only once a copy in it is; an operator's empty folder is left alone
        out["recovery_ours"] = named is None
    except (OSError, NotImplementedError):
        with contextlib.suppress(OSError):
            os.close(rfd)
        out["left"] += 1
        return
    out["recovery_dfd"] = rfd
    for name in names:
        m = _RECOVERY_RE.match(name)
        if m is None:
            out["foreign"] += 1
            continue
        kind = "whole" if m.group(2) else "head"
        try:
            pre = os.lstat(name, dir_fd=rfd)
        except FileNotFoundError:
            continue
        except OSError:
            pre = None
        if pre is None or not stat.S_ISREG(pre.st_mode):
            out["left"] += 1  # a link, a device, a FIFO at a copy's name: never opened, never written
            continue
        try:
            fd = os.open(name, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                             | getattr(os, "O_BINARY", 0),
                         dir_fd=rfd)
        except FileNotFoundError:
            continue
        except OSError:
            out["left"] += 1
            continue
        try:
            fs = os.fstat(fd)
        except OSError:
            fs = None
        if fs is None or not stat.S_ISREG(fs.st_mode) or fs.st_nlink != 1:
            # Another name holds it (writing would reach that file; no record ever names a copy, so it is never the app's by
            # evidence, R840), or not a regular file: never written, kept (R789), let go by the late pass.
            _note_link(fs, refused=True)  # R840: may be the app's corpus data, not positively known (as a segment's, above)
            if fs is not None and stat.S_ISREG(fs.st_mode):
                _HELD.setdefault(generation, []).append((fd, "park", 0))
            else:
                os.close(fd)
            out["left"] += 1
            continue
        if named is not None and m.group(1) not in named:
            _HELD.setdefault(generation, []).append((fd, "park", 0))  # app-only scope: beside no segment a record named
            out["foreign"] += 1
            continue
        # A copy's -shm is the app's log index: rewritten whole like the journal, but in zeros, and its lock bytes taken as a log
        # index's (security read of the -wal/-shm widening): a random frame count would grow a live reader's mapped file.
        is_shm = m.group(2) == "-shm"
        _HELD.setdefault(generation, []).append((fd, "shm_whole" if is_shm else kind, fs.st_size + _HELD_GROWTH))
        head_ok = True
        if kind == "head":
            try:
                n = min(fs.st_size, _SQLCIPHER_PAGE1)
                if n:
                    head_ok = _write_at(fd, os.urandom(n), 0) == n
                os.fsync(fd)
            except OSError:
                head_ok = False
        out["files"].append({"name": name, "seg": "recovery:" + m.group(1), "fd": fd, "kind": kind,
                             "ident": (fs.st_dev, fs.st_ino), "head16": b"", "head_ok": head_ok, "dir_fd": rfd,
                             "rel": f"{RECOVERY_DIR}/{name}", "copy": True, "zeros": is_shm})
        out["recovery_ours"] = True


def _records_before(base: Path, main_db: Path | None) -> list[bytes]:
    """App-only scope (R711), before any write: the at-rest records' bytes, read the one way every reader takes (no-follow, a
    regular file only, bounded), from the data folder and beside the configured main database, in memory only. Never raises."""
    from src.database.at_rest_state import RECORD_NAME, _record_bytes

    folders = [base] + ([main_db.parent] if main_db is not None else [])
    raws = [_record_bytes(f / RECORD_NAME) for f in dict.fromkeys(folders)]
    return [r for r in raws if r]


def _linked_where(f: dict) -> str | None:
    """Row 1532: the folder of a file kept by its path, for the free space where a descriptor cannot say it (Windows)."""
    return str(f["path"].parent) if f.get("path") is not None else None


def _corpus_logs(sweep: dict) -> None:
    """R826, after the record: each segment's log and journal rewritten whole through its kept handle (the coordinator's order:
    page 1, then the record, then the logs), and their names (and each index's) unlinked through the folder handle. A segment's
    own name waits for its outcome (:func:`_corpus_settle`): one without evidence keeps it until its body is rewritten, so a stop
    in between never leaves an unlinked plaintext body no later erase can find (security reads, row 402). Never raises."""
    dfd = sweep.get("dfd")
    if dfd is None and not sweep.get("linked"):
        return
    for f in sweep["files"]:
        if f["kind"] == "whole":  # a recovery copy's -shm is "whole" here and "shm_whole" in _HELD (its lock bytes, zeros)
            # R797 (a): a log holds copies of the salt page, never held to the disk reserve; a recovery copy's -shm holds neither
            # page data nor salt, so it is written in zeros (R854, never random) and held to the reserve like a body
            zeros = bool(f.get("zeros"))
            written, _total, stop = _rewrite_fd(f["fd"], capped=zeros, zeros=zeros, where=_linked_where(f))
            # "Overwritten" until :func:`_corpus_settle` finds its segment proven: a settle that never runs (the drive changed)
            # never leaves a log, or a recovery copy's journal, said "destroyed" (security reads, R854)
            f["state"] = "overwritten" if stop is None else ("partially_overwritten" if written else "not_overwritten")
        if f["kind"] != "head":
            _corpus_unlink(f, dfd, sweep["generation"])


def _corpus_unlink(f: dict, dfd: int | None, generation: int) -> None:
    """One segment file's name unlinked through the folder handle, only while it still holds the file judged (a recovery copy
    through its own folder's handle, R854; a file behind the ``corpus`` link by its real path, row 1532). Never raises."""
    if f.get("path") is not None:
        f["unlinked"] = _linked_unlink(f, generation)
        return
    dfd = f.get("dir_fd", dfd)
    try:
        again = os.lstat(f["name"], dir_fd=dfd)
        if (again.st_dev, again.st_ino) == f["ident"]:
            os.unlink(f["name"], dir_fd=dfd)
            f["unlinked"] = True
    except OSError:
        f["unlinked"] = False


def _corpus_settle(sweep: dict, raws: list[bytes]) -> None:
    """R826: each segment's outcome. With evidence (a header that is not SQLite's AND a record entry ``corpus:seg-<n>`` naming its
    very file by identity and MAC, read before page 1 was destroyed), page 1 destroyed is "destroyed"; without it, the whole file is
    rewritten (R797: its data regions, the disk reserve kept) and said "overwritten" (or "partially overwritten" on a stop). The
    registry and the folder's name are never evidence. Never raises."""
    from src.database.at_rest_state import SEGMENT_PREFIX, record_names_identity

    proven: set[str] = set()
    for f in sweep["files"]:
        if f.get("copy") or f.get("leftover"):
            continue  # R854 / row 537: a recovery copy or a rewrite's leftover is never named by a record; nor its name or folder
        if f["kind"] == "head" and f["head_ok"] and any(
                record_names_identity(raw, f["ident"], f["head16"], name=SEGMENT_PREFIX + f["seg"]) for raw in raws):
            proven.add(f["seg"])
    linked = bool(sweep.get("linked"))
    held = (_LINKED_HELD if linked else _HELD).get(sweep.get("generation", -1), [])
    dfd = sweep.get("dfd")
    for f in sweep["files"]:
        if f["kind"] != "head":
            # A log, journal or index: rewritten whole (or zeroed) already. "Destroyed" only beside a segment with evidence; a log
            # with no proven segment (its main file missing, or without evidence) is "overwritten" (security reads, row 402).
            if f["kind"] == "shm":
                f["state"] = "destroyed" if f["head_ok"] else "not_overwritten"
            if f.get("state") == "destroyed" and f["seg"] not in proven:
                f["state"] = "overwritten"
            elif f["kind"] == "whole" and f.get("state") == "overwritten" and f["seg"] in proven:
                f["state"] = "destroyed"   # a log rewritten whole beside a segment with evidence (never a copy's: R854)
            continue
        if f["seg"] in proven:
            f["state"] = "destroyed"
            if f.get("path") is not None:
                _linked_first_page(f["fd"], _SQLCIPHER_PAGE1)  # row 1532: once more, for a commit that put it back since
            if dfd is not None or f.get("path") is not None:
                _corpus_unlink(f, dfd, sweep.get("generation", -1))
            continue
        written, _total, stop = _rewrite_fd(f["fd"], where=_linked_where(f))
        f["state"] = "overwritten" if stop is None else ("partially_overwritten" if written else "not_overwritten")
        if (dfd is not None or f.get("path") is not None) and stop is None:
            _corpus_unlink(f, dfd, sweep.get("generation", -1))  # its name only now, after its whole body (security reads, row 402); a stop keeps it
        # Security reads (row 402): a holder (this process's pool, another process) can write plaintext pages back into it after
        # this rewrite, so the late pass rewrites it WHOLE, never its page 1 only (as the plaintext main store's body, R817/R818).
        for i, (fd, kind, cap) in enumerate(held):
            if fd == f["fd"] and kind == "head" and linked:
                held[i] = (fd, "body", cap)
            elif fd == f["fd"] and kind == "head":
                # still a main file for the late shut-out pass, which takes its lock bytes after every open and close (Opus read)
                _WHOLE_HEADS.setdefault(sweep.get("generation", -1), set()).add(fd)
                held[i] = (fd, "whole", cap)


def _corpus_report(sweep: dict) -> dict:
    """R826: counts only, never a name: how many segment files were destroyed (with evidence), overwritten in full, short of
    that, or left (not written), and how many items in the folder are not the app's. ``corpus`` says "destroyed" only when every
    file had evidence; else the weakest outcome."""
    counts = {"destroyed": 0, "overwritten": 0, "partially_overwritten": 0, "not_overwritten": 0}
    for f in sweep.get("files", []):
        state = f.get("state", "not_overwritten")
        counts[state] = counts.get(state, 0) + 1
    counts["left"] = sweep.get("left", 0)
    counts["foreign"] = sweep.get("foreign", 0)
    worst: str | None = "destroyed"
    for state in ("overwritten", "partially_overwritten", "not_overwritten"):
        if counts[state]:
            worst = state
    if counts["left"] or sweep.get("state") == "unreached":
        worst = "not_overwritten"
    if not sweep.get("files") and not counts["left"] and sweep.get("state") != "unreached":
        worst = None  # no segment there (or Windows, where steps 5b and 6 rewrite the folder's every byte, as before)
    out: dict = dict(counts)
    out["corpus"] = worst
    # R854: of those files, how many were a torn segment's recovery copy (or its journal) left behind; counted, never named
    out["recovery_copies"] = sum(1 for f in sweep.get("files", []) if f.get("copy"))
    # Row 537: of those files, how many a segment's rewrite left beside it (a rewrite or its journal, a retired segment)
    out["rewrite_leftovers"] = sum(1 for f in sweep.get("files", []) if f.get("leftover"))
    return out


def _copy_kind(name: str) -> str:
    """R823: what a copy is, for the report (count and kind only, never a name)."""
    for kind in ("pre-restore", "pre-encrypt", "pre-country-form", "pre-rebuild", "salvage", "damaged", "rebuild"):
        if kind in name:
            return kind
    return "encrypting" if ".enc-" in name or ".replaced-" in name else "copy"


def _copy_folder(folder: Path, unlisted=None) -> int | None:
    """A folder holding database copies, opened once (security reads, row 402): its copies are then listed, opened, looked at and
    unlinked through this handle, so a folder swapped for a link after the look can never send a write elsewhere. None where the
    platform has no ``dir_fd`` (Windows: by path, as before) or the folder is not there; a folder there that cannot be opened is
    handed to ``unlisted`` (R798). The caller closes it. Never raises."""
    if os.open not in os.supports_dir_fd or os.listdir not in os.supports_fd or os.name != "posix":
        return None
    try:
        return os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except FileNotFoundError:
        return None
    except OSError as exc:
        if unlisted is not None:
            unlisted(exc)
        return None


def _at(p: Path, dfd: int | None) -> tuple[str | Path, dict]:
    """The name and keyword for a call through a folder handle, or the path when there is none."""
    return (p.name, {"dir_fd": dfd}) if dfd is not None else (p, {})


def _copy_take(p: Path, raws: list[bytes], generation: int, *, side: bool = False, dfd: int | None = None) -> dict:
    """R823, the key-material pass for a database copy (security reads, row 402): the evidence read, its identity and the page-1
    write all through ONE descriptor, opened no-follow and non-blocking, so the file judged is the file written. A regular file with
    one name only: another name means writing would reach that file (which may not be the app's), so it is never written (state
    ``refused``). Its header must not be SQLite's AND a record the erase took (``raws``, read before it was destroyed) must hold the
    entry the copy writer bound to this very file (device, inode, MAC of its own first 16 bytes) for state ``head`` (page 1 is
    enough); else ``plain`` (rewritten whole after 5b through the same descriptor). Its name, place, size and the main store being
    encrypted are never evidence. The descriptor stays with this wipe's kept ones (R789: never closed here); on Windows it is the
    caller's to close before the unlink (:func:`_let_go`). Never raises."""
    from src.database.at_rest_state import copy_key, record_names_identity

    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_BINARY", 0)
    where, kw = _at(p, dfd)
    try:
        fd = os.open(where, flags, **kw)
    except FileNotFoundError:
        return {"state": "absent"}
    except OSError:
        try:
            pre = os.lstat(where, **kw)
            return {"state": "refused", "ident": (pre.st_dev, pre.st_ino)}
        except OSError:
            return {"state": "refused"}
    try:
        st = os.fstat(fd)
    except OSError:
        st = None
    posix = os.name == "posix"
    # R839 as amended (row 438): a copy with another name is written only when a record names this very file (its identity and the
    # MAC of its own first 16 bytes, read through this descriptor at the moment of the decision); never its log or journal, which
    # no record names. Without that, refused as before: another name may be a file that is not the app's.
    linked_ok = st is not None and stat.S_ISREG(st.st_mode) and st.st_nlink > 1 and not side and _named_by_record(
        fd, (st.st_dev, st.st_ino), raws, copy_key(p))
    if st is None or not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 and not linked_ok:
        _note_link(st, refused=True)  # R840: may be the app's corpus copy, not positively known (a no-op for one name)
        if st is not None and stat.S_ISREG(st.st_mode) and posix:
            # never written, never probed; kept, as closing could drop this process's locks on it (R789)
            _HELD.setdefault(generation, []).append((fd, "park", 0))
        else:
            os.close(fd)  # Windows has no such locks to drop, and a kept handle would block every later unlink
        return {"state": "refused", **({"ident": (st.st_dev, st.st_ino)} if st is not None else {})}
    if linked_ok:
        _note_link(st, keyed=True)  # the app's own copy, positively: written whatever its other name (the erase guarantee first)
    if posix:
        # written only here and by _rewrite_copy, never by the late pass; still asked about, so another program holding a copy
        # after its rewrite still makes the erase say it may be incomplete (security read, row 402)
        _HELD.setdefault(generation, []).append((fd, "keep", 0))
    ident = (st.st_dev, st.st_ino)
    try:
        head = _read_at(fd, len(_SQLITE_MAGIC), 0)
    except OSError:
        head = b""
    # A copy's log or journal (``side``) is never evidence: it is rewritten whole and said "overwritten" (security reads, row 402).
    evidence = not side and len(head) == len(_SQLITE_MAGIC) and head != _SQLITE_MAGIC and any(
        record_names_identity(raw, ident, head, name=copy_key(p)) for raw in raws)
    n = min(st.st_size, _SQLCIPHER_PAGE1)
    try:
        ok = (_write_at(fd, os.urandom(n), 0) == n) if n else True
        os.fsync(fd)
    except OSError:
        ok = False
    return {"state": "head" if evidence else "plain", "fd": fd, "ident": ident, "head_ok": ok}


def _named_by_record(fd: int, ident: tuple[int, int], raws: list[bytes], name: str) -> bool:
    """R839 as amended: whether one of the records the erase read before any write names the file open on ``fd`` (its identity
    and the MAC of its own first 16 bytes, which must not be SQLite's plaintext header), read through that descriptor. Never
    raises: anything that cannot be read is "not named"."""
    from src.database.at_rest_state import record_names_identity

    if not raws:
        return False
    try:
        head = _read_at(fd, len(_SQLITE_MAGIC), 0)
    except OSError:
        return False
    if len(head) != len(_SQLITE_MAGIC) or head == _SQLITE_MAGIC:
        return False
    try:
        return any(record_names_identity(raw, ident, head, name=name) for raw in raws)
    except Exception:  # noqa: BLE001 - a record that cannot be read names nothing
        return False


def _unlink_same(p: Path, ident: tuple[int, int], dfd: int | None = None) -> bool:
    """Unlink ``p`` only when the name still holds the file with ``ident`` (a file that took the name since is never removed);
    through the folder's handle when there is one."""
    where, kw = _at(p, dfd)
    try:
        now = os.lstat(where, **kw)
        if (now.st_dev, now.st_ino) != ident:
            return False
        _moving()  # row 1613: a helper given up while it looked removes nothing
        os.unlink(where, **kw)
        return True
    except OSError:
        return False


def _let_go(fd: int) -> None:
    """Windows: a copy's handle closed before its name is unlinked (no share-delete open here, so a kept handle blocks the unlink;
    there are no POSIX locks to drop). Elsewhere it stays with this wipe's kept descriptors (R789)."""
    if os.name != "posix":
        with contextlib.suppress(OSError):
            os.close(fd)


def _rewrite_copy(p: Path, fd: int, ident: tuple[int, int], dfd: int | None = None, *, side: bool = False) -> tuple[str, bool]:
    """R823 / R797: a database copy without evidence, rewritten in full through the descriptor :func:`_copy_take` judged it by (its
    data regions, the disk reserve kept: :func:`_rewrite_fd`), then its name unlinked if it still holds that file. Returns the state
    (``"overwritten"``, ``"partially_overwritten"``: a stop part-way, never more, or ``"not_overwritten"``) and whether the name
    went. Never raises. ``side`` (a copy's -wal or -journal, which may hold copies of its salt page; security read A, row 332): never
    held to the disk reserve (R797 (a))."""
    written, _total, stop = _rewrite_fd(fd, capped=not side, where=str(p.parent))
    _let_go(fd)
    # A stop part-way (the disk reserve, a failed write) keeps the name, so what is left is never an unlinked body no later erase
    # can find (security read, row 402)
    gone = _unlink_same(p, ident, dfd) if stop is None else False
    return ("overwritten" if stop is None else ("partially_overwritten" if written > 0 else "not_overwritten")), gone


def _copy_mode(p: Path) -> str:
    """How a copy's side file is destroyed in 5a: ``zeros`` (a -shm index: no page data) or ``whole`` (a ``.json`` side file). A
    database copy and its log or journal go through :func:`_copy_take` instead (R823)."""
    return "zeros" if p.name.endswith("-shm") else "whole"


def _erase_roots(base: Path, *, app_only: bool, unlisted=None, unreached=None, dfd: int | None = None) -> list[Path]:
    """What steps 5b and 6 reach: the data folder whole, or, in a folder the app does not own (R711), each top-level entry the app
    owns there, by name."""
    if not (_present(base, unreached) if dfd is None else _held_present(dfd)):
        return []  # row 387: with the handle, the folder the erase started on, wherever it is now (security read)
    # Row 378 (R836): a shaped folder is never a root itself; the entries in it that fit the app's shapes are (its folder is
    # skipped by the walks, :func:`_shaped_skip`), so what fits no shape stays.
    # Never an entry's own name in the report or the log (R806): an entry of a shaped folder that cannot be looked at makes its
    # FOLDER "could not check" (R798), handed to ``unlisted`` by :func:`_shaped_folder`.
    shaped = [r for folder in _shaped_names() for r in _shaped_folder(base, dfd, folder, shared=app_only, unlisted=unlisted)[0]]
    if not app_only:
        return [base, *shaped]
    from src.safety.data_scope import is_app_owned, owned_spec

    spec = owned_spec(shared=True)  # the app's common names (models, cache, keys...) are left: they may be the operator's
    tops = [Path(e.path) for e in _listing(base, unlisted, dfd) if is_app_owned(e.name, spec=spec) and not _shaped_variant(e.name)]
    # a shaped folder's own name is a root only when it is not a folder (a link is removed, never followed, as before)
    return sorted([t for t in tops if not (t.name in _shaped_names() and _kind(t, None, _At(dfd, t.name) if dfd is not None else None)
                                           == "dir")] + shaped)


def _shaped_variant(name: str) -> bool:
    """Row 378 (security read): a name that is the app's only through an ending stripped from a shaped folder's name
    (``wiki_dumps.tmp``, ``models.oopart``, ``models.<8 hex>.oopart``): the app never writes a folder or file so named, and taking it by name would remove a
    shaped folder's contents whole, never judged. In a folder the app does not own it is left, as any name that is not the app's."""
    from src.safety.data_scope import _SUFFIXES, STRIP_RE

    stem = re.sub(STRIP_RE, "", name)
    for suffix in _SUFFIXES:
        if stem.endswith(suffix):
            stem = stem.removesuffix(suffix)
            if suffix == ".oopart":  # row 733: a copy's own temp is <name>.<8 hex>.oopart (folder_backup._temp_for)
                stem = re.sub(r"\.[0-9a-f]{8}\Z", "", stem)
    return stem != name and stem in _shaped_names()


def _shaped_names() -> tuple[str, ...]:
    from src.safety.data_scope import SHAPED_DIRS

    return tuple(SHAPED_DIRS)


def _shaped_skip(base: Path, dfd: int | None = None) -> set[Path]:
    """Row 378: the shaped folders that are folders, which no walk enters whole: only the entries :func:`_erase_roots` gives for
    them. A FILE at a shaped name is not skipped: it is the app's by its name, overwritten and removed as before (security reads)."""
    return {base / f for f in _shaped_names() if _kind(base / f, None, _At(dfd, f) if dfd is not None else None) == "dir"}


def _shape_now(root: Path, kind: str) -> dict | None:
    """Row 378 (security read): the shape a shaped-folder entry fits as it is NOW (its kind looked at again through the handle the
    walk or the removal uses), or None: an entry judged a file that is a folder by then (or the reverse) is never walked or
    removed. Judged against every shape of its folder: the name was already judged in its scope when it became a root."""
    from src.safety.data_scope import shaped_match, shaped_spec

    return shaped_match(shaped_spec(shared=False).get(root.parent.name, []), root.name, kind)


def _second_shape(root: Path, base: Path) -> dict | None:
    """Row 378 (R837): the shape with a second-level rule that the shaped-folder entry ``root`` fits by name, or None."""
    from src.safety.data_scope import shaped_spec

    try:
        rel = root.relative_to(base).parts
    except ValueError:
        return None
    if len(rel) != 2 or rel[0] not in _shaped_names():
        return None
    from src.safety.data_scope import shaped_match

    shape = shaped_match(shaped_spec(shared=False)[rel[0]], rel[1], "dir")
    return shape if shape is not None and shape.get("second") else None


def _second_ok_fd(fd: int, shape: dict) -> bool | None:
    """R837: whether the folder held by ``fd`` holds only what ``shape`` allows at its first level, looked at through that very
    handle (the folder judged is the folder walked or removed). None when it, or an entry of it, cannot be looked at: "could not
    check" (R798), never the app's and never counted as an item the app did not create."""
    from src.safety.data_scope import second_level_ok

    try:
        kinds = [(n, _kind(Path(n), None, _At(fd, n))) for n in os.listdir(fd)]
    except OSError:
        return None
    if any(k == "unreached" for _n, k in kinds):
        return None
    return second_level_ok(shape, kinds)


def _second_ok_path(p: Path, shape: dict) -> bool | None:
    """:func:`_second_ok_fd` by path (Windows, which has no folder handle here)."""
    from src.safety.data_scope import second_level_ok

    try:
        kinds = [(e.name, _kind(Path(e.path))) for e in os.scandir(p)]
    except OSError:
        return None
    if any(k == "unreached" for _n, k in kinds):
        return None
    return second_level_ok(shape, kinds)


def _shaped_folder(base: Path, dfd: int | None, folder: str, *, shared: bool, unlisted=None) -> tuple[list[Path], int, str]:
    """Row 378 (R836, R837): one shaped folder of the data folder, listed through its own handle (opened no-follow from ``dfd``)
    or by path: ``(the app's entries in it, how many entries are left, state)``. ``state`` is the folder's kind (``dir``, or
    ``absent``, ``link``, ``file``, ``other``, ``unreached``: then nothing in it is judged), ``unlisted`` (R798: handed to
    ``unlisted``, "could not check", nothing counted) or ``partial`` (listed, but an entry of it, or the first level of one with a
    second-level rule, could not be looked at: that entry is neither taken nor counted, and the FOLDER is handed to ``unlisted``,
    never the entry's own name: R806). An entry is the app's when it fits one of the folder's shapes by name and kind and, for a
    shape with a second-level rule, its own first level holds only what the rule allows; anything else (a link, a FIFO, a name
    that fits no shape) is left and counted, never followed, never named (R806)."""
    from src.safety.data_scope import shaped_match, shaped_spec

    p = base / folder
    kind = _kind(p, None, _At(dfd, folder) if dfd is not None else None)
    if kind == "unreached" and unlisted is not None:
        unlisted(OSError(errno.EACCES, "", str(p)))
    if kind != "dir":
        return [], 0, kind
    spec = shaped_spec(shared=shared)[folder]
    mine: list[Path] = []
    left = 0
    unchecked = False
    fd: int | None = None
    try:
        if p in _mounts_below(base):  # row 1326: by the mount table too, where the system does not say which mount a handle is on
            raise OSError(errno.EXDEV, "")
        if dfd is not None:
            fd, err = _open_below(dfd, (folder,))
            if fd is None:
                raise OSError(getattr(err, "errno", None) or errno.EIO, "")
            entries = [(n, _kind(p / n, None, _At(fd, n))) for n in sorted(os.listdir(fd))]
        else:
            entries = [(e.name, _kind(Path(e.path))) for e in sorted(os.scandir(p), key=lambda e: e.name)]
        mounts = _mounts_below(p)
        for name, k in entries:
            if p / name in mounts:  # row 1326: mounted there from another place: left, and named as that
                left += 1
                if unlisted is not None:
                    unlisted(OSError(errno.EXDEV, "", str(p / name)))
                continue
            shape = shaped_match(spec, name, k)
            ok = True if shape is None or not shape.get("second") else _shaped_second_ok(fd, p, name, shape)
            if k == "unreached" or ok is None:
                unchecked = True  # "could not check" (R798): never taken, never counted, never named
                continue
            if shape is None or not ok:
                left += 1
                continue
            mine.append(p / name)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            return [], 0, "absent"
        if unlisted is not None:
            unlisted(OSError(exc.errno, "", str(p)))  # the folder by its path, never a handle number
        return [], 0, "unlisted"
    finally:
        if fd is not None:
            _close_quietly(fd)
    if unchecked and unlisted is not None:
        unlisted(OSError(errno.EACCES, "", str(p)))  # the folder by its path, never the entry's name (R806)
    return mine, left, "partial" if unchecked else "dir"


def _shaped_second_ok(fd: int | None, p: Path, name: str, shape: dict) -> bool | None:
    if fd is None:
        return _second_ok_path(p / name, shape)
    efd, _err = _open_below(fd, (name,))
    if efd is None:
        return None  # could not be opened (a link is never one: it never fits a folder shape): could not check
    try:
        return _second_ok_fd(efd, shape)
    finally:
        _close_quietly(efd)


def _hf_token_pass(base: Path, dfd: int | None, *, shared: bool, track) -> tuple[int, int, list[str]]:
    """Row 378 (coordinator's ruling amending R837): Hugging Face's sign-in token files (data_scope.HF_TOKEN_FILES), credentials,
    in the early pass right after the keys. In a folder the app owns they are taken in ``models/huggingface`` and
    ``cache/huggingface`` by their exact names whatever else the folder holds; in a folder it does not own only in a Hugging Face
    home that fits R837's rule (``models/huggingface``; ``cache/huggingface`` is never the app's there). Regular files only, never
    through a link, each looked at, overwritten and removed through its folder's kept handle (by path without one); plaintext, so
    "overwritten and removed", never "destroyed" (R815). Returns ``(seen, wiped, where one may remain)``: each Hugging Face home
    holding a token file this pass did not take, or could not overwrite and remove, by the app's own folder names only."""
    seen = wiped = 0
    left: list[str] = []
    for folder in ("models", "cache"):
        s_, w_, stays = _hf_token_home(base, dfd, folder, shared=shared, track=track)
        seen += s_
        wiped += w_
        left += [f"{folder}/huggingface"] if stays else []
    return seen, wiped, sorted(set(left))


def _hf_token_home(base: Path, dfd: int | None, folder: str, *, shared: bool, track) -> tuple[int, int, bool]:
    """One Hugging Face home of :func:`_hf_token_pass`: ``(seen, wiped, a token file may remain there)``."""
    from src.safety.data_scope import shaped_match, shaped_spec

    shape = shaped_match(shaped_spec(shared=shared)[folder], "huggingface", "dir")
    hfd: int | None = None
    if dfd is not None:
        hfd, _err = _open_below(dfd, (folder, "huggingface"))  # no-follow at each name; another device refused
        if hfd is None:
            # security reads of row 378: a home that is there and cannot be opened (another drive, no access) may hold a token
            return 0, 0, _kind(base / folder / "huggingface") not in ("absent", "link")
    try:
        return _hf_token_take(base, hfd, folder, shape, shared=shared, track=track)
    finally:
        if hfd is not None:
            _close_quietly(hfd)


def _hf_token_take(base: Path, hfd: int | None, folder: str, shape, *, shared: bool, track) -> tuple[int, int, bool]:
    """The body of :func:`_hf_token_home`, in a frame of its own so its loop has no cleanup around it (src/utils/interrupts.py)."""
    from src.safety.data_scope import HF_TOKEN_FILES

    home = base / folder / "huggingface"
    present = kept(HF_TOKEN_FILES, lambda n: _kind(home / n, None, _At(hfd, n) if hfd is not None else None) == "file")
    ok = None if shape is None else True if not shared or not shape.get("second") else (
        _second_ok_fd(hfd, shape) if hfd is not None else _second_ok_path(home, shape))
    if hfd is None and (_kind(base / folder) != "dir" or _kind(home) != "dir"):
        ok = None  # by path: never through a link at either name
    if present and ok is not True:
        return 0, 0, True  # seen and left: said (a sign-in token may remain), never taken
    seen = wiped = 0
    stays = False
    for n in present:
        _s, overwritten, unlinked = track(home / n, keyed=False) if hfd is None else track(home / n, keyed=False, at=_At(hfd, n))
        seen += _s
        wiped += unlinked
        stays = stays or not (overwritten and unlinked)
    return seen, wiped, stays


def _shaped_settle(base: Path, dfd: int | None, *, shared: bool, unlisted=None, touched: set[str] | None = None) -> dict[str, dict]:
    """Row 378: after step 6 removed the app's entries of each shaped folder, each folder that is now empty is removed (only an
    empty one: :func:`os.rmdir`), and each one still there is measured again: ``{folder: {"left": n, "app_left": m}}``, ``left``
    the entries that are not the app's (a count only, R806), ``app_left`` the app's whose removal failed, ``unlisted`` when it
    could not be listed (R798). A folder that is gone, or not a folder, is not in the answer."""
    out: dict[str, dict] = {}
    for folder in _shaped_names():
        p = base / folder
        if _kind(p, None, _At(dfd, folder) if dfd is not None else None) != "dir":
            continue
        # In a folder the app does not own, only a folder this erase took entries from is removed when empty: an operator's own
        # empty ``models`` (a mount point not mounted, say) is never removed (security read). In the app's own, every one may go.
        if not shared or folder in (touched or ()):
            with contextlib.suppress(OSError):
                if dfd is None:
                    os.rmdir(p)
                else:
                    os.rmdir(folder, dir_fd=dfd)
                continue
        mine, left, state = _shaped_folder(base, dfd, folder, shared=shared, unlisted=unlisted)
        if state not in ("dir", "unlisted", "partial"):
            continue  # gone since, or swapped for something that is not a folder: nothing kept for it
        if shared and not (left or mine or state != "dir") and folder not in (touched or ()):
            continue  # an empty folder the erase took nothing from, in a folder the app does not own: not the erase's to keep or name
        out[folder] = {"left": left, "app_left": len(mine), **({"unlisted": True} if state != "dir" else {})}
    return out


class _Entry(NamedTuple):
    """An entry of a folder listed through its handle (row 387): its name, and the path it is reported by."""

    name: str
    path: str


class _At(NamedTuple):
    """Row 387: where a file the walk reached is, by handle: the folder's descriptor (valid until the walk moves on) and the
    file's name in it. Every look, write and unlink of that file goes through these, never through its path."""

    dfd: int
    name: str


def _unlink_at(p: Path, at: _At | None) -> bool:
    """Row 387: remove the name ``p`` (a link is removed, never followed): by name in the folder the walk holds a handle on when
    ``at`` is given, else by its path. Never raises."""
    try:
        if at is None:
            p.unlink()
        else:
            os.unlink(at.name, dir_fd=at.dfd)
        return True
    except OSError:
        return False


def _walk_fd(hold: tuple[Path, tuple[int, int], int | None] | None) -> int | None:
    """Row 387 (R812 (c), R783): the data folder's handle held from the probe, when this platform can walk, open, look at and unlink
    below a folder by its handle; else None, and the walks go by path with the drive re-checked before each step (Windows, which has
    no folder handle here)."""
    fd = hold[2] if hold is not None else None
    if fd is None:
        return None
    fd_calls = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
    if not (fd_calls and os.rmdir in os.supports_dir_fd and os.listdir in os.supports_fd and shutil.rmtree.avoids_symlink_attacks):
        return None
    return fd


_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)


def _mounts_below(base: Path) -> frozenset[Path]:
    """Row 1326: every mount point below the folder ``base``, spelled from ``base``: a folder or a file attached there from another
    place, on the same disk (a bind mount, which no device number shows) or another. From the system's mount table; empty where there is none
    (macOS and Windows have no same-disk mount: there the device number, or the junction, tells). Never raises."""
    from src.safety.uninstall import _mount_points

    try:
        real = Path(os.path.realpath(base))
        return frozenset(base / m.relative_to(real) for m in map(Path, _mount_points()) if m != real and m.is_relative_to(real))
    except (OSError, ValueError):
        return frozenset()


def answerable(value):
    """``value`` (an erase's report) with every name in it as text a JSON answer can carry: a byte that is no UTF-8 (a lone
    surrogate here) is written as an escape. Without it one such name made a completed wipe answer 500."""
    if isinstance(value, str):
        return value.encode("utf-8", "backslashreplace").decode("utf-8")
    if isinstance(value, dict):
        return {answerable(k): answerable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [answerable(v) for v in value]
    return value


def _mount_unseen(dfd: int, top: Path) -> bool:
    """Row 1326: a mount is at or below ``top`` and the system does not say which mount an open folder is on, so a removal through
    folder handles could not tell it: nothing of ``top`` is then removed (its files went in the walk before)."""
    return _mount_id(dfd) is None and any(m == top or top in m.parents for m in _mounts_below(top.parent))


def _mount_id(fd: int) -> str | None:
    """Row 1326: the id of the mount the open folder ``fd`` was reached through (Linux), or None where the system does not say."""
    try:
        with open(f"/proc/self/fdinfo/{fd}", encoding="ascii", errors="replace") as f:
            return next((ln.split(":", 1)[1].strip() for ln in f if ln.startswith("mnt_id:")), None)
    except (OSError, ValueError):
        return None


def _rmtree_by_path(top: Path, *, top_may_be_mounted: bool = False) -> None:
    """``shutil.rmtree`` for a platform without folder handles, which never enters a mount (row 1326): with one at or below ``top``
    nothing is removed here (the walk before it already took the app's files), and the folder is said as not removed."""
    if _mounts_below(top) or not top_may_be_mounted and top in _mounts_below(top.parent):
        return
    shutil.rmtree(top, ignore_errors=True)


def _open_below(base_fd: int, parts: tuple[str, ...]) -> tuple[int | None, OSError | None]:
    """Row 387: the folder ``parts`` below the held data folder, opened one name at a time from its handle with ``O_NOFOLLOW |
    O_DIRECTORY`` (a link or a junction is never entered, a folder swapped for one is refused). ``(handle, None)``, the caller closes
    it, or ``(None, the error)``. Each folder is reopened from the data folder's handle, so the walk holds at most two handles."""
    cur = base_fd
    try:
        dev = os.fstat(base_fd).st_dev
        mount = _mount_id(base_fd)
        for part in parts:
            nxt = os.open(part, _DIR_FLAGS, dir_fd=cur)
            if cur != base_fd:
                _close_quietly(cur)
            cur = nxt
            if os.fstat(cur).st_dev != dev:
                # security read (row 387): a drive mounted on a folder below is never entered, the folder is named as not checked
                raise OSError(errno.EXDEV, "")
            now = _mount_id(cur) if mount is not None else None
            if mount is not None and now != mount:
                # row 1326: another folder of the same disk mounted there (no other device number); with no answer this once, "could
                # not check", never said to be a mount
                raise OSError(errno.EXDEV if now is not None else errno.EIO, "")
        return (os.dup(cur) if cur == base_fd else cur), None
    except OSError as exc:  # EMFILE included: the folder is named as not checked, the erase goes on (security read, row 387)
        if cur != base_fd:
            _close_quietly(cur)
        return None, exc


def _close_quietly(fd: int) -> None:
    with contextlib.suppress(OSError):
        os.close(fd)


def _fd_folder(fd: int, top: Path, parts: tuple[str, ...], stack: list, skips: set[Path], unreached, mounted=None):
    """Row 387: one folder of :func:`_fd_files`, listed through its handle ``fd``: its sub-folders go on ``stack`` (a link never
    does), its other entries are yielded with where they are. An entry that cannot be looked at goes to ``unreached`` (R798). One
    that ``mounted`` takes (row 1326: a mount point) is neither entered nor yielded."""
    for name in sorted(os.listdir(fd)):
        p = top / name
        kind = _kind(p, unreached, _At(fd, name))
        if kind in ("absent", "unreached") or p in skips:
            continue  # R806: a foreign keys entry that is a link to a file, or a file, is left too
        if mounted is not None and mounted(p):
            continue
        if kind == "dir":
            stack.append((*parts, name))
            continue
        yield p, _At(fd, name)


def _fd_files(base_fd: int, base: Path, start: tuple[str, ...], skips: set[Path], onerror, unreached):
    """Row 387: :func:`_files_under` for one root, walked from the data folder's handle held from the probe: every folder is reached
    by name from that handle and listed through its own, so a drive (or a folder of it) swapped while the walk runs is never
    reached by its path. The handle yielded with a file is valid until the walk moves on."""
    mounted = _mount_filter(base, onerror)
    stack: list[tuple[str, ...]] = [start]
    while stack:
        parts = stack.pop()
        top = Path(base, *parts)
        fd, err = _open_below(base_fd, parts)
        if fd is None:
            onerror(OSError(getattr(err, "errno", None) or errno.EIO, "", str(top)))  # the folder by its path, never a handle number
            continue
        try:
            yield from _fd_folder(fd, top, parts, stack, skips, unreached, mounted)
        except OSError as exc:
            onerror(OSError(exc.errno, "", str(top)))
        finally:
            _close_quietly(fd)


def _mount_filter(base: Path, onerror):
    """Row 1326: a test of whether an entry below ``base`` is a mount point or in one, which hands each mount point to ``onerror`` (``EXDEV``) so that
    it is named as left alone. A mounted FILE is known by this only: it has no folder to open."""
    mounts = _mounts_below(base)

    def mounted(p: Path) -> bool:
        at = next((m for m in mounts if m == p or m in p.parents), None)
        if at is None:
            return False
        onerror(OSError(errno.EXDEV, "", str(at)))
        return True

    return mounted


def _files_under(roots: list[Path], base: Path, onerror, skip: Path | set[Path] | None = None, unreached=None,
                 base_fd: int | None = None):
    """Every file under ``roots``, never following a link or a junction below them, as ``(path, at)``. The data folder itself is
    entered even when it is a link (the operator put it there); a top-level entry that is a link is yielded as itself, so it is
    removed, never followed. A folder below that cannot be looked at is handed to ``unreached`` (R798), never dropped as if it were a
    link. With ``base_fd`` (row 387, :func:`_walk_fd`), each root is walked from that handle and ``at`` says where each file is by
    handle (valid until the next item); else ``at`` is None and the walk goes by path."""
    skips = skip if isinstance(skip, set) else ({skip} if skip is not None else set())
    if base_fd is not None:
        yield from _fd_roots(roots, base, base_fd, skips, onerror, unreached)
        return
    mounted = _mount_filter(base, onerror)
    for root in roots:
        if root != base and mounted(root):
            continue
        if root != base:
            kind = _kind(root, unreached)
            if kind == "unreached":
                continue
            if kind not in ("dir", "link") and root.parent != base and _shape_now(root, kind) is None:
                continue  # row 378: judged a folder, a file now (or not a plain file): never written, counted at the end
            if kind != "dir":
                yield root, None
                continue
        if root in skips:
            continue
        if root != base and root.parent != base and _shape_now(root, "dir") is None:
            continue  # row 378: judged a file, a folder now: never walked, counted as left at the end
        shape = _second_shape(root, base) if root != base else None
        if shape is not None and _second_ok_path(root, shape) is not True:
            continue  # row 378 (R837): no longer only what its rule allows: not walked, counted as left at the end
        for top, dirs, names in os.walk(root, onerror=onerror):
            dirs[:] = [d for d in dirs if Path(top, d) not in skips and _kind(Path(top, d), unreached) == "dir" and not mounted(Path(top, d))]
            for name in names:
                if Path(top, name) in skips or mounted(Path(top, name)):
                    continue  # R806: a foreign keys entry that is a link to a file, or a file, is left too
                yield Path(top, name), None


def _fd_roots(roots: list[Path], base: Path, base_fd: int, skips: set[Path], onerror, unreached):
    """Row 387: :func:`_files_under` by handle. A root is the data folder itself or one of its top-level entries (:func:`_erase_roots`),
    looked at by name through the data folder's handle; a root that is not a folder is yielded as itself."""
    mounted = _mount_filter(base, onerror)
    for root in roots:
        if root in skips or root != base and mounted(root):
            continue
        if root == base:
            yield from _fd_files(base_fd, base, (), skips, onerror, unreached)
            continue
        if root.parent != base:
            yield from _fd_shaped_root(root, base, base_fd, skips, onerror, unreached)
            continue
        kind = _kind(root, unreached, _At(base_fd, root.name))
        if kind in ("absent", "unreached"):
            continue
        if kind != "dir":
            yield root, _At(base_fd, root.name)
            continue
        yield from _fd_files(base_fd, base, (root.name,), skips, onerror, unreached)


def _fd_shaped_root(root: Path, base: Path, base_fd: int, skips: set[Path], onerror, unreached):
    """Row 378: one entry of a shaped folder (``<data>/<folder>/<name>``), reached from the data folder's handle through its
    folder's own handle (opened no-follow). A folder whose shape has a second-level rule (R837) is judged again through the very
    handle the walk then goes on from, so the folder judged is the folder walked; one that no longer fits is not walked (it is
    counted as left when the folder is measured at the end)."""
    folder, name = root.parent.name, root.name
    parent, err = _open_below(base_fd, (folder,))
    if parent is None:
        onerror(OSError(getattr(err, "errno", None) or errno.EIO, "", str(root.parent)))
        return
    try:
        kind = _kind(root, unreached, _At(parent, name))
        if kind in ("absent", "unreached"):
            return
        if kind == "link":
            yield root, _At(parent, name)  # removed, never followed or written (step 6 unlinks a link)
            return
        if _shape_now(root, kind) is None:
            return  # no longer what it was judged (a file swapped for a folder, say): never walked, counted at the end
        if kind != "dir":
            yield root, _At(parent, name)
            return
        efd, err = _open_below(parent, (name,))
        if efd is None:
            onerror(OSError(getattr(err, "errno", None) or errno.EIO, "", str(root)))
            return
        try:
            shape = _second_shape(root, base)
            if shape is not None and _second_ok_fd(efd, shape) is not True:
                return
            yield from _fd_files(efd, root, (), skips, onerror, unreached)
        finally:
            _close_quietly(efd)
    finally:
        _close_quietly(parent)


def _remove_judged(parent: int, name: str, shape: dict) -> None:
    """R837: remove the folder ``name`` below ``parent`` only when, looked at through the handle the removal uses, it still holds
    only what ``shape`` allows; each of its entries goes through that handle, then the folder itself (only an empty one)."""
    efd, _err = _open_below(parent, (name,))
    if efd is None:
        return
    judged = None
    try:   # judged and removed through the ONE handle: a folder swapped in between is never acted on (Opus read of row 378)
        judged = _judged_names(efd, shape)
        if judged is not None:
            _remove_names(efd, judged)
    finally:
        _close_quietly(efd)
    if judged is None:
        return
    with contextlib.suppress(OSError):
        os.rmdir(name, dir_fd=parent)


def _judged_names(fd: int, shape: dict) -> list[tuple[str, str]] | None:
    """R837 (security reads of row 378): the entries of the folder held by ``fd`` with their kinds, from the ONE listing the
    rule judged, or None when that listing does not fit ``shape`` (or cannot be read): only these names are ever removed, so an
    entry made after the judgement is never taken unjudged."""
    from src.safety.data_scope import second_level_ok

    try:
        kinds = [(n, _kind(Path(n), None, _At(fd, n))) for n in os.listdir(fd)]
    except OSError:
        return None
    if any(k == "unreached" for _n, k in kinds) or second_level_ok(shape, kinds) is not True:
        return None
    return sorted(kinds)


def _remove_names(efd: int, judged: list[tuple[str, str]]) -> None:
    """Each judged entry of the folder held by ``efd``, removed through it only while it is still of the kind it was judged."""
    for child, kind in judged:
        now = _kind(Path(child), None, _At(efd, child))
        if now != kind:
            continue  # no longer what was judged: left
        if kind == "dir":
            _rmtree_at(efd, child)
            continue
        with contextlib.suppress(OSError):
            os.unlink(child, dir_fd=efd)


def _remove_shaped(roots: list[Path], base: Path, dfd: int | None) -> None:
    """Row 378: the app's entries of the shaped folders (``<data>/<folder>/<name>``), each looked at and removed through its
    folder's handle (by path without ``dfd``); a link is removed, never followed; a folder with a second-level rule (R837) only
    while it still fits it."""
    for root in roots:
        if root.parent == base or root == base:
            continue
        shape = _second_shape(root, base)
        if dfd is None:
            kind = _kind(root)
            if kind == "link":
                with contextlib.suppress(OSError):
                    root.unlink()
            elif kind == "dir" and _shape_now(root, kind) is not None and (shape is None or _second_ok_path(root, shape) is True):
                _rmtree_by_path(root)
            continue
        if _mount_unseen(dfd, root):
            continue
        parent, _err = _open_below(dfd, (root.parent.name,))
        if parent is None:
            continue
        try:
            kind = _kind(root, None, _At(parent, root.name))
            if kind == "link":
                with contextlib.suppress(OSError):
                    os.unlink(root.name, dir_fd=parent)
            elif kind == "dir" and _shape_now(root, kind) is None:
                pass  # no longer what it was judged: left, counted at the end
            elif kind == "dir" and shape is not None:
                _remove_judged(parent, root.name, shape)
            elif kind == "dir":
                _rmtree_at(parent, root.name)
        finally:
            _close_quietly(parent)


def _remove_app_folders(roots: list[Path], dfd: int | None = None, *, files: bool = False) -> None:
    """The app's own folders, once their files are destroyed; a top-level link of ours is removed, never followed. With ``dfd``
    (row 387: the data folder's handle held from the probe), each is looked at and removed by name through that handle. With
    ``files``, any other entry goes too (the whole folder's removal, as ``shutil.rmtree`` would take it)."""
    for root in roots:
        if dfd is not None and _mount_unseen(dfd, root):
            continue
        at = _At(dfd, root.name) if dfd is not None else None
        kind = _kind(root, None, at) if at is not None else _kind(root)
        if kind == "link" or files and kind in ("file", "other"):
            with contextlib.suppress(OSError):
                if at is None:
                    root.unlink()
                else:
                    os.unlink(at.name, dir_fd=at.dfd)
        elif kind == "dir":
            if at is None:
                _rmtree_by_path(root)
            else:
                _rmtree_at(at.dfd, at.name)


def _rmtree_at(dfd: int, name: str) -> None:
    """Row 387 (security reads): ``shutil.rmtree(name, dir_fd=dfd)`` that never crosses into another device: a folder below on
    another device (a drive mounted there) is left whole, never emptied. A link is removed, never followed. Iterative, each folder
    reopened from ``dfd`` by :func:`_open_below` (one handle at a time, any depth). Never raises."""
    stack: list[tuple[tuple[str, ...], bool]] = [((name,), False)]
    while stack:
        parts, emptied = stack.pop()
        if emptied:
            _rmdir_below(dfd, parts)
            continue
        fd, _err = _open_below(dfd, parts)
        if fd is None:
            continue  # a link, another device, or not openable: left
        stack.append((parts, True))
        try:
            for entry in os.listdir(fd):
                try:
                    st = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISDIR(st.st_mode):
                    stack.append(((*parts, entry), False))
                    continue
                with contextlib.suppress(OSError):
                    os.unlink(entry, dir_fd=fd)
        except OSError:
            pass  # a listing that failed: the folder's rmdir then fails, and it is said as not removed
        finally:
            _close_quietly(fd)


def _rmdir_below(dfd: int, parts: tuple[str, ...]) -> None:
    parent, _err = _open_below(dfd, parts[:-1])
    if parent is None:
        return
    try:
        os.rmdir(parts[-1], dir_fd=parent)
    except OSError:
        pass
    finally:
        _close_quietly(parent)


def _same_folder(base: Path, dfd: int) -> bool:
    """Row 387: whether ``base`` (followed, as the hold was taken on its real path) still leads to the folder held by ``dfd``."""
    try:
        held, now = os.fstat(dfd), os.stat(base)
    except OSError:
        return False
    return (held.st_dev, held.st_ino) == (now.st_dev, now.st_ino)


def _held_present(dfd: int) -> bool:
    """Row 387 (security read): whether the folder held by ``dfd`` still exists, wherever it is now (a removed folder has no link)."""
    try:
        return os.fstat(dfd).st_nlink > 0
    except OSError:
        return False


def _remove_base(base: Path, dfd: int | None) -> bool:
    """Step 6's removal of a data folder the app owns. With ``dfd`` (row 387), every entry goes by name through the folder's handle
    held from the probe, then the folder itself only while the path still leads to that very folder (a drive swapped since keeps
    its folder; :func:`os.rmdir` removes only an empty one). A data folder that is a link is left, as ``shutil.rmtree`` leaves one.
    Whether the folder the erase started on is gone: with ``dfd``, only when this removal removed that very folder (one moved away
    mid-erase is emptied through its handle and never said to be removed; security read, row 387)."""
    if dfd is None:
        with contextlib.suppress(OSError):
            _rmtree_by_path(base, top_may_be_mounted=True)
        return not _present(base)
    if _kind(base) == "link" and _same_folder(base, dfd):
        return False  # the data folder is a link to the held folder: left, as rmtree left it
    _remove_app_folders([base / e.name for e in _listing(base, None, dfd)], dfd, files=True)
    try:
        held, now = os.fstat(dfd), os.lstat(base)
        if (held.st_dev, held.st_ino) != (now.st_dev, now.st_ino):
            return False  # the path leads elsewhere now: that folder is never removed, the held one is not at its path
        os.rmdir(base)
    except OSError:
        return False
    return True


def _left_entries(base: Path, dfd: int | None = None, *, shaped: set[str] | None = None) -> dict[str, list[str]]:
    """What an app-only erase left at the top of the data folder, by name (never opened or read): ``others`` the app does not
    own, ``common`` the app's common names left because they may be the operator's, ``not_removed`` the app's own that a
    removal failed on (each also named in ``overwrite_failures`` when its overwrite failed). The ``shaped`` folders (row 378) are
    kept on purpose and counted by what they hold, so none of the three names them."""
    from src.safety.data_scope import is_app_owned, owned_spec

    full, shared = owned_spec(), owned_spec(shared=True)
    left: dict[str, list[str]] = {"others": [], "common": [], "not_removed": []}
    for name in sorted(e.name for e in _listing(base, None, dfd) if e.name not in (shaped or ())):
        kind = ("others" if _shaped_variant(name)  # row 378: never the app's in a folder it does not own (security read)
                else "not_removed" if is_app_owned(name, spec=shared) else "common" if is_app_owned(name, spec=full) else "others")
        left[kind].append(name)
    return left


def quick_crypto_erase(
    confirm: bool = False, *, data_dir: Path | None = None, hold_for_rescrub: bool = False, hold_generation: int = 0,
    settle: bool = True, off_drive_only: bool = False, audit_dir: Path | None = None,
) -> dict:
    """Instant crypto-erase then remove the data dir. Requires ``confirm=True``.

    Order: (1) in three passes, the salt page of each encrypted DB (main, custody, lanes), then the app's at-rest record
    (overwritten and unlinked, R828 (2)), then each -shm head zeroed and each WAL and journal whole (they hold copies of page 1),
    then the salt pages again, unlinked; (2) the on-disk
    keys; (3) the DuckDB cache header and key sidecar; (4) ``anchors.db`` whole; (5) the in-memory passphrase;
    (5a) the copies the app made of a database beside it, wherever it is (an encrypted one head-only, a plaintext one whole);
    (5b) the head of every other file under the data dir (encrypted snapshots and copies); (6) a full overwrite and
    unlink of everything left, then ``rmtree``. In a data folder the app does not own (R711), 5b and 6 reach only the app's
    own entries and the folder is kept (``scope`` in the report). No link is written through except the app's own databases. Fast at any corpus size (the encrypted body is never rewritten —
    its key is gone). ``data_dir`` overrides the target (tests/tools). (5c) The app's log folder (row 1238), after the
    passphrase and before step 6: every file in it overwritten whole and removed, the real one for the default store, ``audit_dir``
    when given (tests/tools); none for an explicit ``data_dir`` without it. Reported apart (``audit_logs``), never in the counts.

    ``hold_for_rescrub`` (the panic wipe, POSIX only) keeps a descriptor on every main file, -wal and -journal before
    it is unlinked, so :func:`rescrub_held` can destroy what a transaction already under way writes into the unlinked
    file after this returns (its commit puts page 1, salt included, back on the disk), under ``hold_generation`` (one wipe's own).
    Without it the erase keeps them only while it runs and lets them go before it returns.

    Either way (R792), once every key is destroyed the erase looks for ANOTHER process holding the store, goes on rewriting
    through the kept descriptors while one is seen (at most :data:`_HOLDER_BOUND_S`, never waiting when none is), and reports
    ``other_holder``: ``"none"``, ``"held"`` (one was seen holding the store during the erase, even if it let go before the end: the erase may be incomplete) or
    ``"unknown"`` (it could not tell; always so on Windows, where an open file cannot be found from here). Only "none" is a
    clean erase, and it means none was SEEN (a process holding no lock at that moment, or one on another machine sharing the
    folder over a network file system, is not). ``settle`` False (the panic wipe, which closes its pool and takes the app
    offline first) leaves that step to :func:`finish_holder_check`, which the caller then runs."""
    if not confirm:
        raise PermissionError("quick_crypto_erase requires confirm=True (this is irreversible)")
    own = not hold_for_rescrub
    generation = new_hold_generation() if own else hold_generation
    missed: list[str] = []
    root_token = _ERASE_ROOT.set(None)  # the erase sets its data folder; put back as it was when it ends
    links_token = _LINK_NOTES.set(None)
    partials_token = _PARTIALS.set(None)
    drive_fds: list[int] = []
    from src.paths import erase_owned

    try:
        # R802: the erase latches its folder before it touches a byte; its own overwrites, on this thread, are the writes let through.
        with erase_owned():
            report = _quick_crypto_erase(data_dir=data_dir, generation=generation, missed=missed, close_own_pool=own,
                                         drive_fds=drive_fds, off_drive_only=off_drive_only, audit_dir=audit_dir)
            report["files_not_kept"] = len(missed)  # a count: the names are never reported
            if not (off_drive_only or report.get("drive_absent") or report.get("drive_lost")):
                from src.database.shut_out import erase_kept

                # Row 1678: a library replaced less than a minute ago has no name left for the erase to find it by. After the keys, so
                # nothing here holds those up, and before the erase takes its own locks.
                erase_kept()
            if own:
                # R818 (b): the pool was closed before the erase (close_own_pool); its count says whether it really was.
                finish_plaintext_rewrite(report, generation, report.get("own_connections_open", 0))
            if settle or own:
                finish_holder_check(report, generation)
        if settle or own:
            settle_removed(report)  # R802 (5): after the last log line of this erase
        return report
    finally:
        for fd in drive_fds:  # R812 (c): this erase's own descriptors, never another's; the drive is never held past the erase
            with contextlib.suppress(OSError):
                os.close(fd)
        _ERASE_ROOT.reset(root_token)
        _LINK_NOTES.reset(links_token)
        _PARTIALS.reset(partials_token)
        if own:
            rescrub_held(close=True, generation=generation, settle=False)
            _let_go_deleted()
            retry_names_left(generation, last=True)  # row 590 (Windows): its pool and its descriptors are closed now


def _let_go_deleted() -> None:
    """Row 1678: after a closing pass, the lock module's descriptors on the files the erase removed. Never raises."""
    with contextlib.suppress(Exception):
        from src.database.shut_out import let_go_deleted

        let_go_deleted()


def _fold_held_shorts(report: dict, generation: int) -> None:
    """Row 332 (security read A, Opus read): a kept descriptor's whole rewrite that stopped short in a late pass (the reserve, an
    error) counts in the report as "partially overwritten", each once, and the clean guarantee is never said beside it, as the
    uninstall watcher says it (``held_short``). The closing pass after the report is made can only log it. No loop runs under the
    lock or a handler (src/utils/interrupts.py)."""
    with _HELD_LOCK:
        shorts = dict(_HELD_SHORT.get(generation, {}))
        said = _HELD_SHORT_SAID.setdefault(generation, set())
        already = set(said)
    new = {fd: v for fd, v in shorts.items() if fd not in already}
    if not new:
        return
    with _HELD_LOCK:
        said.update(new)
    report["partially_overwritten"] = report.get("partially_overwritten", 0) + len(new)
    report["partial_bytes_done"] = report.get("partial_bytes_done", 0) + sum(w for w, _t in new.values())
    report["partial_bytes_known"] = report.get("partial_bytes_known", 0) + sum(t for _w, t in new.values())
    limit = report.get("limit")
    if not isinstance(limit, str) or _PARTIAL_SENTENCE in limit or report.get("drive_absent"):
        return  # R809: the absent drive's sentence stands alone
    if limit.endswith(_LIMIT_NOTE):
        report["limit"] = limit[: -len(_LIMIT_NOTE)] + _PARTIAL_SENTENCE + " " + _DEFENCE_TAIL.lstrip()
    elif report.get("drive_lost"):
        report["limit"] = limit + " " + _PARTIAL_SENTENCE  # R809: the drive's sentence is said first
    else:
        report["limit"] = _PARTIAL_SENTENCE + " " + limit


def finish_holder_check(report: dict, generation: int) -> str:
    """R792: take the kept files' lock bytes, go on rewriting while another process still holds the store (bounded), and set
    ``report["other_holder"]``; when it is not "none", ``report["limit"]`` says the corpus may still be recoverable instead of
    the clean guarantee. Returns the state. Never raises."""
    # Row 622: taken off the report here, whatever follows, so the API never carries a second copy that a later edit of the limit
    # (settle_removed, the panic route) would leave stale.
    detail = report.pop("limit_detail", None) or ["", ""]
    try:
        shut_out_held(generation)
        state = settle_other_holders(generation)
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - an erase result is never lost to its own bookkeeping, nor to a Ctrl-C
        state = HOLDER_UNKNOWN
    # Row 1610: what the check before a long overwrite saw counts too (R796: a holder seen at any point is never "none").
    early = _EARLY_HOLDER.pop(generation, HOLDER_NONE)
    if early == HOLDER_HELD or early != HOLDER_NONE and state == HOLDER_NONE:
        state = early
    _fold_held_shorts(report, generation)  # before the limit below is built from the counts
    if report.get("files_not_kept") and state == HOLDER_NONE:
        state = HOLDER_UNKNOWN  # a file of the store that could not be kept could not be asked either
    # R805 (a): this process's own connections that the erase could not close count as a holder too: a lock the process holds
    # itself is never seen by the probe above (POSIX locks of one process do not conflict), so it is counted, not probed.
    own_open = report.get("own_connections_open", 0)
    if own_open is None and state == HOLDER_NONE:
        state = HOLDER_UNKNOWN
    elif own_open:
        state = HOLDER_HELD
    report["other_holder"] = state
    if state != HOLDER_NONE and report.get("drive_absent"):
        return state  # R809: the drive's own sentence stands alone; the store this would speak of is on the drive, untouched
    if state != HOLDER_NONE:
        # Row 622: the holder sentence is ADDED to what the erase already said (key material left, copies, segments, keys, links,
        # folders not removed), never put in its place; only the closing guarantee gives way to the not-clean one. A drive that
        # went away keeps its own limit's shape (its sentence, then this), as the erase's own limit does.
        pre, post = ("", "") if report.get("drive_lost") else (detail[0], detail[1])
        report["limit"] = (
            (_drive_failure_sentence(report) + " " if report.get("drive_lost") else "")  # R809: said first, whatever else is said
            + pre + _incomplete_sentences(report) + post
            + (_NOT_CLEAN_PLAIN_SENTENCE + _DEFENCE_TAIL if _guarantee_state(report) is True and report.get("separate_stores")
               else _LIMIT_NOTE_NOT_CLEAN if _guarantee_state(report) is True
               else _NOT_CLEAN_PLAIN_SENTENCE + " " + _clean_note(_guarantee_state(report)))
            + (" " + _UNLISTED_SENTENCE if report.get("unlisted_folders") else "")
        )
        _LOG.warning("CRYPTO-ERASE: %s", "another program had the database open during the erase; the erase may be "
                     "incomplete" if state == HOLDER_HELD else "could not check whether another program had the database open")
    return state


def _head_at_verdict(path: Path, pin: tuple) -> str | None:
    """Row 600 (R892): the kind of the first 16 bytes of the very file pinned (``"sqlite"`` or ``"other"``), read now, at the
    encrypted verdict, through :func:`src.database.connect.store_reader` (a read that never drops this process's locks: R789; on
    Windows a private handle closed at once). None when the bytes cannot be read, are short, or the descriptor is not on the pinned
    (device, inode). Never raises."""
    try:
        from src.database.connect import read_at, store_reader

        with store_reader(path) as fd:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != tuple(pin[:2]):
                return None
            return _header_kind(read_at(fd, len(_SQLITE_MAGIC), 0))
    except Exception:  # noqa: BLE001 - an unread head is "not established", never "encrypted"
        return None


#: Row 617 (R905 as amended): the body sample. Windows of :data:`_SQLCIPHER_PAGE1` bytes at aligned offsets after page 1 (the page
#: size need not be known: inside an encrypted store every window is ciphertext whatever the page size). Every window when the store
#: has at most :data:`_BODY_ALL` of them; else the first :data:`_BODY_FIRST` (the schema and b-tree roots live early), the last
#: :data:`_BODY_LAST` and :data:`_BODY_SPREAD` spread evenly between.
_BODY_ALL = 96
_BODY_FIRST = 32
_BODY_LAST = 16
_BODY_SPREAD = 48
#: Pearson's chi-square of a window's byte histogram against uniform (255 degrees of freedom: mean 255, sd 22.6). Uniform bytes
#: exceed 400 with a probability of the order of 1e-8 per window (Wilson-Hilferty, about 5.5 sd), and a failing window only costs
#: a full overwrite; any SQLite page holding text, integers, cell pointers or free space is far above it.
_BODY_CHI2_MAX = 400.0
#: A run of this many equal bytes never occurs in ciphertext (about 4096 x 256^-15 per window) and is what free space, zeroed
#: tails and padding look like in a plaintext page.
_BODY_RUN_MAX = 16
#: A tail window shorter than this cannot be judged (too few bytes per histogram bin) and fails.
_BODY_TAIL_MIN = 1024


def _window_looks_keyed(b: bytes) -> bool:
    """Row 617: whether one window looks like ciphertext: long enough, no run of :data:`_BODY_RUN_MAX` equal bytes, and a byte
    histogram close enough to uniform (:data:`_BODY_CHI2_MAX`). Anything else, a short read included, is "not ciphertext"."""
    n = len(b)
    if n < _BODY_TAIL_MIN:
        return False
    run, prev = 0, -1
    for x in b:
        run = run + 1 if x == prev else 1
        if run >= _BODY_RUN_MAX:
            return False
        prev = x
    counts = [0] * 256
    for x in b:
        counts[x] += 1
    e = n / 256
    return sum((c - e) * (c - e) for c in counts) / e <= _BODY_CHI2_MAX


#: SQLite's lock-byte page, at 1 GiB, is never written by SQLite (zeros, or a hole), in a plaintext store as in an encrypted one,
#: so it is never sampled; up to the largest page size, 64 KiB, as the page size is not known here (security read A).
_LOCK_PAGE = (1 << 30, (1 << 30) + 65536)


def _body_offsets(size: int) -> list[tuple[int, int]]:
    """Row 617: the ``(offset, length)`` windows sampled from a file of ``size`` bytes, page 1 (the first window) and SQLite's
    lock-byte page never among them; a tail shorter than a window is sampled as itself. Computed arithmetically, never by listing
    every window (security read A: listing them at 100 GiB took a second and over a gigabyte, before the salt is destroyed)."""
    w = _SQLCIPHER_PAGE1
    full = size // w
    count = full - 1  # windows 1 .. full-1
    if count <= _BODY_ALL:
        idx = list(range(1, full))
    else:
        first = list(range(1, 1 + _BODY_FIRST))
        last = list(range(full - _BODY_LAST, full))
        lo, hi = 1 + _BODY_FIRST, full - _BODY_LAST  # the windows between: lo .. hi-1
        step = (hi - lo) / _BODY_SPREAD
        idx = sorted(set(first + [lo + int(i * step) for i in range(_BODY_SPREAD)] + last))
    out = [(i * w, w) for i in idx]
    if size > full * w and full >= 1:
        out.append((full * w, size - full * w))
    return [(o, n) for o, n in out if o + n <= _LOCK_PAGE[0] or o >= _LOCK_PAGE[1]]


#: Row 617 (R905 as amended again, 00:53Z): a store larger than :data:`_BODY_ALL` windows is proven keyed only once at least this many
#: NON-ZERO windows were examined and every one passed; a window of zeros only is replaced by another draw.
_BODY_NONZERO_MIN = 64
#: ...within this many windows read in all (1.5 MiB), the base sample included; fewer non-zero windows within it: not proven keyed.
_BODY_BUDGET = 384


def _body_extra_offsets(size: int) -> Iterator[tuple[int, int]]:
    """Row 617: the replacement windows of a store larger than :data:`_BODY_ALL` windows, in a fixed order (van der Corput, base 2)
    over the windows between the first :data:`_BODY_FIRST` and the last :data:`_BODY_LAST`, each spread as far as possible from the
    ones before it; lazily, a bounded number of candidates, never a list of every window; SQLite's lock-byte page skipped."""
    w = _SQLCIPHER_PAGE1
    full = size // w
    lo, hi = 1 + _BODY_FIRST, full - _BODY_LAST
    span = hi - lo
    if span <= 0:
        return
    for k in range(1, 4 * _BODY_BUDGET):
        f, denom, x = 0.0, 0.5, k
        while x:
            f += denom * (x & 1)
            x >>= 1
            denom /= 2
        o = (lo + int(f * span)) * w
        if o + w <= _LOCK_PAGE[0] or o >= _LOCK_PAGE[1]:
            yield (o, w)


def _body_looks_keyed(fd: int) -> bool:
    """Row 617 (R905 as amended, then amended again 2026-12-02 00:53Z): the store's own evidence that its body is encrypted, read
    through ``fd`` at explicit offsets. A window of zeros only (every byte zero) carries no data byte and is neutral: it is replaced
    by another draw. Every NON-ZERO window examined must look like ciphertext (:func:`_window_looks_keyed`), and there must be at
    least N of them within the budget: for a store of up to :data:`_BODY_ALL` windows after page 1, every window is examined and N
    is half of them, rounded up, at least one; for a larger store N is :data:`_BODY_NONZERO_MIN` (64) within
    :data:`_BODY_BUDGET` (384) windows read, the base sample (:func:`_body_offsets`) first, then :func:`_body_extra_offsets`. A
    failing non-zero window, too few non-zero windows, a short read or any error is False: "not proven keyed", so the body is
    overwritten in full and the state is not established. Never raises.

    Page granularity: windows are 4 KiB, aligned to 4 KiB, so a page of 512 to 4096 bytes lies whole inside one window, and a window
    with a single non-zero byte of any page is never zero. A window inside a larger page (8 to 64 KiB) that is all zeros holds no
    data byte either; the page's other bytes lie in other windows, which are judged on their own.

    What it cannot see, stated: a plaintext store whose every examined non-zero window is uniformly high-entropy, e.g. one holding
    only already-compressed or encrypted blobs in overflow pages, with no b-tree page, schema text, cell-pointer array or free space
    in any examined window. The app's article bodies ARE zlib blobs (``CompressedText``), but its stores also hold the schema,
    titles, URLs, dates and their indexes, whose pages sit among the first windows and fail the test (security read B measured 48
    to 97 failing windows of 96 on app-like plaintext stores, at every page size). At page sizes under 4096 the destroyed first window
    also takes SQLite pages 2 to 4 (early schema and root pages), so a store whose only other content is blob payload is that limit. Luck cannot carry a structured plaintext page:
    one run of 16 equal bytes, or a skewed byte histogram, fails its window, and N windows must all pass."""
    try:
        w = _SQLCIPHER_PAGE1
        size = os.fstat(fd).st_size
        base = _body_offsets(size)
        small = size // w - 1 <= _BODY_ALL
        need = max(1, (len(base) + 1) // 2) if small else _BODY_NONZERO_MIN
        nonzero = 0

        def judge(off: int, n: int) -> int:  # 1 passed, 0 zeros only (neutral), -1 failed or short
            b = _read_at(fd, n, off)
            if len(b) != n:
                return -1
            if b.count(0) == n:
                return 0
            return 1 if _window_looks_keyed(b) else -1

        for off, n in base:  # the base sample is always read whole: the first, the spread and the last windows
            v = judge(off, n)
            if v < 0:
                return False
            nonzero += v
        if not small:
            seen = {o for o, _n in base}
            read = len(base)
            for off, n in _body_extra_offsets(size):  # zero windows replaced, until N non-zero windows or the budget
                if nonzero >= need or read >= _BODY_BUDGET:
                    break
                if off in seen:
                    continue
                seen.add(off)
                read += 1
                v = judge(off, n)
                if v < 0:
                    return False
                nonzero += v
        return nonzero >= need
    except Exception:  # noqa: BLE001 - an unread body is "not proven keyed", never "encrypted"
        return False


def _body_at_verdict(path: Path, pin: tuple) -> bool:
    """Row 617: :func:`_body_looks_keyed` on the very file pinned, read now, at the encrypted verdict, as :func:`_head_at_verdict`
    reads its head (:func:`src.database.connect.store_reader`, the descriptor checked to be on the pinned (device, inode)). False on
    any doubt. Never raises."""
    try:
        from src.database.connect import store_reader

        with store_reader(path) as fd:
            st = os.fstat(fd)
            if (st.st_dev, st.st_ino) != tuple(pin[:2]):
                return False
            return _body_looks_keyed(fd)
    except Exception:  # noqa: BLE001 - an unread body is "not proven keyed", never "encrypted"
        return False


def _keyed_evidence_kept(main_db: Path | None, generation: int) -> tuple[int, int] | None:
    """The (device, inode) of the main database when this process read it under a key (:func:`opened_with_key`), asked BEFORE
    anything is opened here: the descriptor test inside it must be met by the app's own pool, never by this function's descriptor
    (security read). On POSIX a descriptor on that very file (no-follow, a regular file, the identity just asked about) is then kept
    among this wipe's (closed only by the late pass, R789), so its inode cannot pass to another file before the pin; on Windows
    nothing is opened (an open handle without share-delete would block the delete, and the answer there needs no descriptor).
    None otherwise. Never raises."""
    if main_db is None:
        return None
    from src.database.connect import opened_with_key

    real = _real(main_db)
    try:
        st0 = os.lstat(real)
    except OSError:
        return None
    if not stat.S_ISREG(st0.st_mode):
        return None
    ident = (st0.st_dev, st0.st_ino)
    keyed = opened_with_key(ident)  # while no descriptor of the erase's own is open on it
    if os.name == "nt":
        return ident if keyed else None
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
                     | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    # Kept whatever it is (a regular file this process's pool may hold: closing it would drop the pool's locks); never written.
    _HELD.setdefault(generation, []).append((fd, "keep", 0))
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    if not keyed or not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != ident:
        return None
    return ident


def _close_own_pool() -> int | None:
    """R805 (a), for an erase outside the panic wipe (which closes the pool itself, after the key is gone): close this process's own
    pool on the store when that store is in the folder being erased (latched by now), before a byte is overwritten. Returns the
    connections still open after it (checked out by a thread: ``Engine.dispose`` cannot close those), ``None`` when that cannot be
    told, ``0`` when the store is elsewhere. Never raises."""
    try:
        from src.database import session
        from src.paths import erased_folder_of

        db_file = getattr(session, "DB_FILE", None)
        if not db_file or not erased_folder_of(db_file):
            return 0
        n = session.dispose_engine().get("checked_out")
        return n if isinstance(n, int) else None
    except Exception:  # noqa: BLE001 - not knowing is "unknown", never "none"
        return None


def _install_root() -> Path:
    """The folder the app runs from (the checkout, or site-packages on a wheel install), as ``logging_config`` places ``audit/``."""
    return Path(__file__).resolve().parent.parent.parent


def _default_audit_dir() -> Path:
    """The app's log folder: the one ``src/utils/logging_config`` placed its handlers in when that module is loaded (so the erase
    reaches the folder the logs are in, whatever the environment says now), else worked out as that module does (``OO_AUDIT_DIR``,
    else ``audit/`` in the install folder) without importing it, which makes the folder: the erase never makes one."""
    lc = sys.modules.get("src.utils.logging_config")
    placed = getattr(lc, "AUDIT_DIR", None) if lc is not None else None
    if isinstance(placed, (str, os.PathLike)):
        return Path(os.path.abspath(placed))
    return Path(os.path.abspath(os.environ.get("OO_AUDIT_DIR") or (_install_root() / "audit")))


def _audit_dir_is_the_default(audit_dir: Path, held: tuple[int, int] | None = None) -> bool:
    """Row 1238 (round 4 to 6 reads): whether ``audit_dir`` is the app's own ``audit/`` in its own git checkout (``pyproject.toml``,
    ``src/safety`` and ``.git`` in the install folder), whatever ``OO_AUDIT_DIR`` says: the app owns every file there, so the erase
    takes every regular file in it, not only the names on the list. Judged by identity: the checkout's ``audit`` entry must be a real
    folder (never a link or junction to somewhere else) and the very folder the erase holds (``held``, else ``audit_dir`` looked at
    without following a link). A wheel install's ``audit/`` sits in site-packages, which other packages share, and a source copy
    without ``.git`` cannot be told from one: there the list applies."""
    root = _install_root()
    try:
        if not ((root / "pyproject.toml").is_file() and (root / "src" / "safety").is_dir() and (root / ".git").exists()):
            return False
        own = root / "audit"
        isjunction = getattr(os.path, "isjunction", None)
        if isjunction is not None and isjunction(own):
            return False
        st = os.lstat(own)
        if not stat.S_ISDIR(st.st_mode) or st.st_ino == 0 or os.path.ismount(own):
            return False  # a volume with no inode numbers cannot tell folders apart; a mount point is another volume's folder
        if held is None:
            looked = os.lstat(audit_dir)
            if not stat.S_ISDIR(looked.st_mode):
                return False
            held = (looked.st_dev, looked.st_ino)
        return (st.st_dev, st.st_ino) == held
    except (OSError, ValueError):
        return False


def _release_audit_handlers(audit_dir: Path) -> int:
    """Row 1238 (R1112): the app's own log handlers writing into ``audit_dir`` are made inert, taken off their loggers and closed,
    so the files can be removed (on Windows an open file cannot be) and nothing writes there again in this process (the erase's own
    lines then go to the console only). Inert first: a closed file handler reopens its file on the next record, so a thread that had
    already picked the handler up would otherwise make the file again after the erase. Never raises. Returns how many were released."""
    try:
        real = os.path.realpath(audit_dir)
    except (OSError, ValueError):
        return 0
    n = 0
    try:
        # a snapshot: another thread making a logger meanwhile must not stop the erase (the table is a live dict)
        loggers = [logging.getLogger(), *(lg for lg in list(logging.Logger.manager.loggerDict.values()) if isinstance(lg, logging.Logger))]
    except Exception:  # noqa: BLE001 - never stops the erase; the root logger alone is still looked at
        loggers = [logging.getLogger()]
    for lg in loggers:
        for h in list(lg.handlers):
            name = getattr(h, "baseFilename", None)
            if not isinstance(name, str):
                continue
            try:  # only a handler writing straight into the folder (the app writes no subfolder there)
                inside = real in {os.path.dirname(os.path.realpath(name)), os.path.realpath(os.path.dirname(os.path.abspath(name)))}
            except (OSError, ValueError):
                inside = False
            if not inside:
                continue
            with contextlib.suppress(Exception):
                h.emit = lambda record: None  # type: ignore[method-assign]  # a record already on its way writes nothing
                h.setLevel(logging.CRITICAL + 1)
            with contextlib.suppress(Exception):
                lg.removeHandler(h)
            with contextlib.suppress(Exception):
                h.close()
            n += 1
    return n


def _audit_by_handle() -> bool:
    """Row 1238: whether this platform can walk the log folder by handle (POSIX), as step 6 walks the data folder (row 387)."""
    return (os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
            and os.rmdir in os.supports_dir_fd and os.listdir in os.supports_fd)


#: Row 1238 (round 2 and 3 reads): the shapes of the names the app writes in its log folder: a log file and its rotations, the row-1237
#: marker, and the lock sidecars and temps of either. Only a name whose base is one of the app's own log files
#: (:func:`_app_log_files`) is erased; anything else in the folder is left untouched and named apart, never erased and never counted
#: against the erase.
_LOG_NAME_SHAPE = re.compile(
    r"(?P<base>[A-Za-z0-9_][A-Za-z0-9_.-]*?\.log|\.api-log-query-text-removed\.json|\.logs-typed-text-removed\.json)(?:\.(?P<rot>[1-9]\d{0,2}))?"
    r"(?:\.lock|\.tmp\.\d+\.\d+|\.tmp\.\d+\.[0-9a-f]{12})?")
#: On a filesystem that ignores letter case (Windows, macOS), ``API.LOG`` is the file the ``api.log`` handler appends to.
_CASELESS_NAMES = sys.platform in ("win32", "darwin")
_MARKER_BASE = ".api-log-query-text-removed.json"
#: Row 1241: the other logs' clean-up marker (``log_typed_scrub``), beside row 1237's; it names no text, and is the app's.
_TYPED_MARKER_BASE = ".logs-typed-text-removed.json"


def _app_log_files() -> frozenset[str]:
    """The app's own log file names: the fixed list, and any set up under another name in this process (never raises). A name not
    ending in ``.log`` (none today: every ``setup_logging`` call names one, the guard test holds them to the list) matches only as
    itself, never its rotations or sidecars."""
    try:  # read only if loaded: importing it makes its log folder, and the erase never makes one
        logging_config = sys.modules["src.utils.logging_config"]
        return frozenset((*logging_config.APP_LOG_FILES, *logging_config.OPENED_LOG_FILES, _MARKER_BASE, _TYPED_MARKER_BASE))
    except Exception:  # noqa: BLE001 - the fixed list below is the same as the module's
        return frozenset(("api.log", "api.keyword.log", "api.keyword_analysis.log", "duckduckgo.log",
                          "services.article_intelligence.log", "source_management_api.log", "source_manager.log", _MARKER_BASE,
                          _TYPED_MARKER_BASE))


def _log_rotations() -> int:
    """How many rotations each log keeps (``logging_config.LOG_ROTATIONS``; 5, the same, if it cannot be read)."""
    try:  # read only if loaded (as above)
        n = int(sys.modules["src.utils.logging_config"].LOG_ROTATIONS)
        return n if n > 0 else 5
    except Exception:  # noqa: BLE001 - the module's own value
        return 5


def _is_app_log_name(name: str, own: frozenset[str]) -> bool:
    key = name.casefold() if _CASELESS_NAMES else name
    names = {n.casefold() for n in own} if _CASELESS_NAMES else own
    if key in names:
        return True
    m = _LOG_NAME_SHAPE.fullmatch(key)
    if m is None or (m.group("rot") is not None and int(m.group("rot")) > _log_rotations()):
        return False
    return m.group("base") in names


def _identity(p) -> tuple[int, int] | None:
    try:
        st = os.stat(p)
    except (OSError, ValueError):
        return None
    return (st.st_dev, st.st_ino)


def _home_identity() -> tuple[int, int] | None:
    try:
        return _identity(Path.home())
    except (RuntimeError, KeyError, OSError):  # no home folder to be found: nothing to compare with
        return None


def _audit_refusal(audit_dir: Path, held: tuple[int, int], data_base: Path | None) -> str | None:
    """Row 1238: why the log folder is not erased at all, or None, judged by the identity of the folder the erase holds (case and
    links do not matter): it is a filesystem root or the home folder, or it is the data folder or one of its parents. A log folder
    inside the data folder is erased here like any other (round 5 reads: the data folder's own erase may leave it, when that folder
    is not the app's own and only the app's entries go)."""
    try:
        real = Path(os.path.realpath(audit_dir))
        if held in {_identity(real.anchor), _home_identity()} - {None}:
            return "not the app's own log folder"
        if data_base is not None:
            data = Path(os.path.realpath(data_base))
            if held in {_identity(q) for q in (data, *data.parents)}:
                return "it holds the data folder"
    except (OSError, ValueError, RuntimeError):
        return "could not be looked at"
    return None


def _erase_audit_logs(audit_dir: Path, track, unlisted, *, data_base: Path | None = None, whole: bool | None = None,
                      data_whole: bool = False, drive_off: bool = False) -> dict:
    """Row 1238 (R1112): every file the app writes in its log folder, rotated ones included, overwritten whole and removed by the
    same ``_track`` as the stores (a file that also has another name is removed but not written; a failed write is said there too). A
    link or other non-file with one of the app's names is removed, never written through. Anything else in the folder is not the
    app's: left untouched and named apart (``kept``). Only the folder's own entries (the app writes no subfolder there). The folder
    is opened once without following a link and checked to be the folder looked at; on POSIX every look, write and unlink goes through
    that handle (row 387's method), on Windows by path. Never raises.

    Returns ``{"folder", "path" (full), "seen", "overwritten", "removed_not_overwritten", "left", "kept"}`` (``not_erased`` too when
    the folder was not erased at all): ``overwritten`` counts the files written whole AND removed; ``removed_not_overwritten``
    names what was removed without being written in full (a link, a file that also had another name, a write that failed or stopped
    at the drive's reserve), whose content may still be on the disk; ``left`` names the app's files still there when the folder is
    read again afterwards; ``kept`` what is not the app's (empty for a folder inside the data folder, whose own erase decides those).
    Never a file's content."""
    out: dict = {"folder": audit_dir.name, "path": os.path.abspath(audit_dir), "seen": 0, "overwritten": 0,
                 "removed_not_overwritten": [], "left": [], "kept": []}
    if drive_off and data_base is not None and _under(audit_dir, data_base):
        # R809/R812 (round 9 read): the data drive was not there, was another one, or was to be left whole: nothing under its path
        # is read or erased, the log folder there included; named as not erased, never claimed. The app's handlers on it stop
        # first (only descriptors closed), so nothing more is written there either.
        _release_audit_handlers(audit_dir)
        return _audit_not_reached(audit_dir, "on the data drive, which was not erased")
    kind = _kind(audit_dir)
    if kind == "absent":
        return out
    if kind == "unreached":
        return _audit_not_reached(audit_dir, "could not be looked at")
    if kind != "dir":
        _release_audit_handlers(audit_dir)  # the app's handlers writing through the link stop: nothing more is written there
        return _audit_not_reached(audit_dir, "a link or not a folder")  # never followed, never claimed
    own = _app_log_files()

    def one(p: Path, at: _At | None, entry_kind: str) -> None:
        if entry_kind != "file":  # a link, a FIFO, a device with an app's name: removed, never opened
            if _unlink_at(p, at):
                out["removed_not_overwritten"].append(p.name)
            return
        seen, overwritten, unlinked = track(p, keyed=False) if at is None else track(p, keyed=False, at=at)
        out["seen"] += 1 if seen else 0
        if unlinked and overwritten is True:
            out["overwritten"] += 1
        elif unlinked:
            out["removed_not_overwritten"].append(p.name)

    by_handle = _audit_by_handle()
    fd: int | None = None
    try:
        before = os.lstat(audit_dir)
        if by_handle:
            fd = os.open(audit_dir, _DIR_FLAGS)
    except OSError:
        return _audit_not_reached(audit_dir, "could not be opened")
    try:
        now = os.fstat(fd) if fd is not None else before  # Windows: no folder handle here, the walk goes by path
        held = (now.st_dev, now.st_ino)
        if held != (before.st_dev, before.st_ino):
            return _audit_not_reached(audit_dir, "changed while it was opened")
        _release_audit_handlers(audit_dir)  # first, even for a folder refused below: step 6 may yet remove it (Windows: closed files)
        why = _audit_refusal(audit_dir, held, data_base)
        if why is not None:
            return _audit_not_reached(audit_dir, why)
        if whole is None:  # the checkout's own folder, by the identity of the folder held: every file in it is the app's
            whole = _audit_dir_is_the_default(audit_dir, held)
        lister: int | Path = fd if fd is not None else audit_dir
        try:
            names = sorted(os.listdir(lister))
        except OSError as exc:
            if unlisted is not None:
                unlisted(OSError(exc.errno, "", str(audit_dir)))  # by its path, never a handle number
            return _audit_not_reached(audit_dir, "could not be listed")
        _audit_erase_names(audit_dir, names, fd, one, own, whole)
        try:
            after = sorted(os.listdir(lister))  # read again: what a writer made meanwhile is named too
        except OSError:
            return _audit_not_reached(audit_dir, "could not be listed again")
        if fd is None and _identity(audit_dir) != held:
            return _audit_not_reached(audit_dir, "changed during the erase")
        mine = _audit_mine(audit_dir, after, fd, own, whole)
    finally:
        if fd is not None:
            _close_quietly(fd)
    out["left"] = sorted(n for n in after if n in mine)
    # what is not the app's: named as left untouched, unless the folder sits in a data folder that step 6 then erases whole and
    # counts (``data_whole``); in a data folder whose erase takes only the app's entries they stay, so they stay named
    in_data = data_whole and _audit_in_data_folder(audit_dir, data_base)
    out["kept"] = [] if in_data else sorted(n for n in after if n not in mine)
    out["removed_not_overwritten"] = sorted(set(out["removed_not_overwritten"]) - set(out["left"]))
    return out


def _audit_in_data_folder(audit_dir: Path, data_base: Path | None) -> bool:
    if data_base is None:
        return False
    try:
        data = _identity(os.path.realpath(data_base))
        if data is None or data[1] == 0:  # no inode numbers: cannot be told, so the entries stay named
            return False
        return data in {_identity(q) for q in Path(os.path.realpath(audit_dir)).parents}
    except (OSError, ValueError):
        return False


def _erase_earlier_audit_folder(first: dict, logs_dir: Path | None, track, unlisted, base: Path, data_whole: bool,
                                drive_off: bool = False) -> dict:
    """Row 1238 (round 7 reads): the install folder's own ``audit/`` when the logs now go elsewhere (``OO_AUDIT_DIR``): erased as any
    log folder is (by the app's names unless it is a git checkout's own), and folded into ``first``: its counts added, its names
    given by full path, a folder not erased given as its full path among what is left (so never clean). ``OO_AUDIT_EARLIER_DIR``
    names another folder in its place (the test suite points it at its own, so no test reaches a developer's real logs). Never
    raises."""
    earlier = Path(os.path.abspath(os.environ.get("OO_AUDIT_EARLIER_DIR") or (_install_root() / "audit")))
    try:
        if logs_dir is not None and _same_folder_erased(first, logs_dir, earlier):
            return first
        second = _erase_audit_logs(earlier, track, unlisted, data_base=base, data_whole=data_whole, drive_off=drive_off)
    except Exception as exc:  # noqa: BLE001 - the wipe goes on; the folder is named as left
        log_failure(_LOG, "could not erase the install folder's log folder", exc, level=logging.WARNING)
        second = _audit_not_reached(earlier, "the step failed")
    if not audit_logs_said(second):
        return first
    where = second.get("path") or os.path.abspath(earlier)
    out = dict(first)
    for key in ("removed_not_overwritten", "left", "kept"):
        # the earlier folder's first: the 20-name cap on every line then never hides them behind the first folder's
        out[key] = [*(os.path.join(where, n) if n != "." else where for n in second.get(key, [])), *first.get(key, [])]
    out["seen"] = int(first.get("seen", 0)) + int(second.get("seen", 0))
    out["overwritten"] = int(first.get("overwritten", 0)) + int(second.get("overwritten", 0))
    return out


def _same_folder_erased(first: dict, logs_dir: Path, earlier: Path) -> bool:
    """Whether the earlier folder is the one the first pass already erased: the same path, or the same identity on a volume with inode
    numbers (with none, two folders cannot be told apart, so the earlier one is gone through too). A first folder not erased (a link,
    a refusal) never counts: the earlier one is then gone through on its own."""
    if first.get("not_erased"):
        return False
    if os.path.abspath(logs_dir) == os.path.abspath(earlier):
        return True
    one, two = _identity(logs_dir), _identity(earlier)
    return one is not None and one[1] != 0 and one == two


def _audit_erase_names(audit_dir: Path, names: list[str], fd: int | None, one, own: frozenset[str], whole: bool) -> None:
    """Each entry of the log folder that is the app's, in a frame with no cleanup around its loop (src/utils/interrupts.py: the
    command-line wipe runs this on the main thread)."""
    for name in names:
        _audit_erase_name(audit_dir, name, fd, one, own, whole)


def _audit_erase_name(audit_dir: Path, name: str, fd: int | None, one, own: frozenset[str], whole: bool) -> None:
    at = _At(fd, name) if fd is not None else None
    entry_kind = _kind(audit_dir / name, None, at)
    if entry_kind not in ("file", "link", "other"):
        return  # a folder (the app writes none there) or one that cannot be looked at: named by the re-read
    if whole or _is_app_log_name(name, own):
        one(audit_dir / name, at, entry_kind)


def _audit_mine(audit_dir: Path, names: list[str], fd: int | None, own: frozenset[str], whole: bool) -> set[str]:
    """Of what is still in the log folder, the entries that are the app's (a file, a link or other non-folder with one of its names,
    any such entry in its own folder): the rest is not the app's. Loop with no cleanup around it, as above."""
    mine: set[str] = set()
    for name in names:
        if _audit_is_mine(audit_dir, name, fd, own, whole):
            mine.add(name)
    return mine


def _audit_is_mine(audit_dir: Path, name: str, fd: int | None, own: frozenset[str], whole: bool) -> bool:
    if _kind(audit_dir / name, None, _At(fd, name) if fd is not None else None) == "dir":
        return False
    return whole or _is_app_log_name(name, own)


def _audit_not_reached(audit_dir: Path, why: str = "not reached") -> dict:
    """Row 1238: the log folder's report when the erase did not erase it (the step failed, or the folder is not one the erase may
    empty): named by its full path as not erased, never said to be gone."""
    return {"folder": audit_dir.name, "path": os.path.abspath(audit_dir), "not_erased": why, "seen": 0, "overwritten": 0,
            "removed_not_overwritten": [], "left": ["."], "kept": []}


def _names_said(names) -> str:
    """File names for a terminal line: a character that is not printable shown as ``?`` (a name is never a control sequence), at most
    20, then how many more."""
    shown = ["".join(c if c.isprintable() else "?" for c in str(n)) for n in list(names)[:20]]
    more = len(list(names)) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def audit_logs_said(a) -> bool:
    """Row 1238: whether the log folder has a line to say (it held anything, or it was not erased); an absent or empty folder has none."""
    return isinstance(a, dict) and bool(a.get("not_erased") or a.get("seen") or a.get("removed_not_overwritten") or a.get("left")
                                        or a.get("kept"))


def audit_logs_sentence(report: dict) -> str | None:
    """Row 1238 (R1112): the log folder's line for the command-line wipes (the page says the same in its own words, x12); None when
    the folder held nothing (absent or empty: nothing was outside the data folder there)."""
    a = report.get("audit_logs")
    if not isinstance(a, dict) or not audit_logs_said(a):
        return None
    if a.get("not_erased"):  # what else the report names (the install folder's earlier audit/, by full path) is said after it
        line = (f"The app's log folder ({_names_said([a.get('path') or a.get('folder') or 'audit'])}) was not erased "
                f"({_names_said([a['not_erased']])}): remove the log files in it by hand.")
    else:
        line = (f"The app's log folder ({_names_said([a.get('path') or a.get('folder') or 'audit'])}): {a.get('overwritten', 0)} of "
                f"{a.get('seen', 0)} files overwritten and removed.")
    gone = [str(x) for x in (a.get("removed_not_overwritten") or [])]
    if gone:
        line += (" Removed but not overwritten in full (a link, a file that also had another name, or a write that failed), so their "
                 "content may still be on the disk: " + _names_said(gone) + ".")
    left = [str(x) for x in (a.get("left") or []) if str(x) != "."]  # "." is the folder not erased, said above
    if left:
        line += " These are still in it, so the erase of the logs is not complete: remove them by hand. " + _names_said(left) + "."
    kept = [str(x) for x in (a.get("kept") or [])]
    if kept:
        line += " Not the app's, left untouched: " + _names_said(kept) + "."
    return line


def _quick_crypto_erase(*, data_dir: Path | None, generation: int, missed: list[str], close_own_pool: bool = False,
                        drive_fds: list[int] | None = None, off_drive_only: bool = False, audit_dir: Path | None = None) -> dict:
    """The erase itself (see :func:`quick_crypto_erase`); keeps its descriptors under ``generation`` and names in ``missed``
    each file of a store that existed but could not be kept."""

    from src.database.connect import opened_with_key

    global _LAST_ERASE_ENCRYPTED, _LAST_ERASE_SEPARATE
    _LAST_ERASE_SEPARATE = False
    _LAST_ERASE_ENCRYPTED = None  # an erase that raises leaves no earlier erase's answer behind (the scrub then fails closed)

    paths = _resolve(data_dir)
    base: Path = paths["base"]
    # R809: a marked data drive that is not there (or a different drive at its path) is never touched: nothing under the data folder
    # is read, erased, scoped or removed. What the overrides keep elsewhere (DATABASE_URL, OO_COLUMNAR_DIR) and the passphrase held
    # in memory are still erased, and counted apart. A drive that IS there has its device read now and again at the end (R809).
    drive = _drive_state(base) if data_dir is None else "unwatched"
    # Row 388: the panic CLI asked for what is OUTSIDE a drive it found not there; a drive there again by now (plugged in while
    # the question waited) is left whole, exactly as if it were still away: the operator never agreed to erase it.
    drive_returned = off_drive_only and drive not in ("absent", "unidentified")
    if drive_returned:
        drive = "absent"
    drive_absent = drive in ("absent", "unidentified")
    drive_unidentified = drive == "unidentified"
    anchor = _drive_anchor(base) if drive == "ok" else None
    # R812 (c): the drive's identity, held from here (a descriptor on POSIX), and its id, read before the erase forgets it.
    # THE WINDOW THAT REMAINS: the identity is re-checked before each step that writes on the drive (1, keys, cache, anchors, copies,
    # the walks, the removal), never per file. Row 387: on POSIX the walks of 5b and step 6 and the removal go from the handle held
    # here (:func:`_walk_fd`): every folder is reached by name from it and every file is looked at, written and unlinked by name in
    # its folder's own handle, so a drive (or a folder) swapped mid-walk is never reached by its path. Windows has no folder handle
    # here: its walks go by path, and a drive swapped between a re-check and the writes after it (in the long rewrite of step 6,
    # minutes) is reached by its path; that window stays, stated.
    hold = _drive_hold(base, drive_fds if drive_fds is not None else []) if drive == "ok" else None
    # Row 387: a folder on no marked drive gets the same handle for its walks (a folder swapped for a link mid-erase is never
    # followed); one on a drive that is not there gets none (nothing on it is touched).
    walk_hold = hold if drive == "ok" else _drive_hold(base, drive_fds if drive_fds is not None else []) if drive == "unwatched" else None
    walk_fd = _walk_fd(walk_hold)
    if walk_fd is None and drive in ("ok", "unwatched") and os.name == "posix":
        # security read (row 387): said, never silent; the walks then go by path, the drive re-checked before each step
        _LOG.warning("CRYPTO-ERASE: no handle on the data folder could be held; its walks go by path")
    want_id: str | None = None
    if drive == "ok":
        with contextlib.suppress(Exception):
            from src.safety.data_volume import expected_id

            want_id = expected_id()
    drive_stopped = False  # R812 (c): the drive changed after the erase wrote on it: nothing more is touched there
    drive_forgotten = False  # R812 (b): the erase made the app forget the drive's id (never restored)
    pinned = 0  # R812: connections on the drive kept open (never closed) for the rest of the process; -1: could not tell
    if drive_absent:
        pinned = _pin_drive(base)  # before the first close point below (_close_own_pool, the serves, the lane pools)
        paths = _off_drive_paths(paths, base)
        _LOG.error("CRYPTO-ERASE: the data drive was not present or could not be identified; nothing on it was checked or "
                   "erased, and its data still exists")
    _latch(base)  # R802: before a byte is touched; for the rest of the process
    _latch_outside(paths, base)  # a store the overrides put outside the folder is latched too (its exact files only)
    if drive == "ok" and close_own_pool and not drive_absent and not _drive_same(hold, want_id, marker=True):
        # R812 (c): changed before this process's own pool is closed (a close deletes <db>-wal/-shm BY PATH): the (a) case.
        drive_absent = drive_unidentified = True
        pinned = _pin_drive(base)
        paths = _off_drive_paths(paths, base)
    # R819 (1), delta security read (row 396): disposing the app's own pool forgets every keyed read, so the evidence is taken
    # first, and a descriptor is kept on that very file (with this wipe's, never closed here: R789) so its inode cannot pass to
    # another file before the pin below is read.
    keyed_asked = close_own_pool and not drive_absent   # row 598: whether the answer below is the only one the verdict may use
    keyed_before = _keyed_evidence_kept(paths.get("main_db"), generation) if keyed_asked else None
    own_open = _close_own_pool() if close_own_pool else 0  # R805 (a): after the latch, so no new connection opens on the store
    links: dict[str, set] = {"keyed": set(), "left": set(), "refused": set(), "key": set()}
    _LINK_NOTES.set(links)  # R839/R840: put back by quick_crypto_erase when the erase ends
    # R797 (c), row 332: every whole rewrite that stopped short (disk reserve, error), as (path, bytes written, bytes known); never
    # "destroyed", and any one makes the result "may be incomplete". Put back by quick_crypto_erase when the erase ends.
    partials: list[tuple[str, int, int, tuple[int, int] | None]] = []
    _PARTIALS.set(partials)
    _ERASE_ROOT.set(base)  # every log line of this erase is masked against its own data folder, never src.paths.data_dir
    # R711. Is the data folder the app's own? One the app did not choose that also holds other files (the operator's home folder, a
    # drive root, a mount point, a projects folder) is never walked whole or removed: steps 5b and 6 reach only the entries the app
    # owns there (src/safety/data_scope.py, by name, its common names such as "models" excepted), the keys folder keeps whatever is
    # not a key of the app's, and the report names every top-level entry left. Read before a byte is touched; bounded (the scan
    # stops at the first entry the app does not own). A scope that cannot be read is treated as shared: leaving an operator's file
    # is recoverable, destroying it is not.
    try:
        from src.safety.data_scope import folder_scope

        scope = {"broad": False, "reason": "drive_absent"} if drive_absent else folder_scope(base)
    except Exception as exc:  # noqa: BLE001 - an erase must never be blocked by bookkeeping
        log_failure(_LOG, "could not read the data folder's scope; erasing the app's own files only", exc, level=logging.WARNING)
        scope = {"broad": True, "reason": "unknown"}
    app_only = bool(scope["broad"])
    # R806 (2): in a folder of the app's own, ``keys`` is the app's by its CONTENT, never by its name: a real folder holding only the
    # names the app writes there (data_scope.keys_folder_state). One that holds anything else, or is a link, is "foreign": only the
    # app's key files in it go, the rest is left, and so is the data folder. One that cannot be listed is "could not check" (R798) and
    # is left the same way. (In a folder the app does not own, keys is a common name and already handled that way.) Read-only.
    keys_state = "absent"
    if not app_only and not drive_absent:
        try:
            from src.safety.data_scope import keys_folder_state

            keys_state = keys_folder_state(paths["keys_dir"])
        except Exception:  # noqa: BLE001 - not knowing is "could not check", never "the app's"
            keys_state = "unlisted"
    keys_foreign = keys_state in ("foreign", "unlisted")
    seen = wiped = 0
    headers: list[str] = []
    head_reals: set[str] = set()  # the same, by real path: a lane or custody file of the same name is never the main one (security read)
    keys_destroyed: list[str] = []
    # Files that existed but whose destructive overwrite itself failed (e.g. ENOSPC on a
    # CoW filesystem mid-write) -- unlink may still have succeeded, but that is deletion,
    # not destruction. Reported honestly rather than folded into "headers_destroyed" /
    # "keys_destroyed", which must only ever mean the overwrite actually completed.
    overwrite_failures: list[str] = []

    # R798: every folder a walk could not list, in every walk of this erase (the keys folder, the copies beside each database, the
    # app's own entries of a shared folder, steps 5b and 6). Any one of them makes the result "may be incomplete": the files in it
    # were never checked, so nothing here is called destroyed.
    unlisted_folders: list[str] = []
    mounts_left: list[str] = []

    def _unlisted(failed_listing) -> None:  # a folder a walk cannot list is named (its path only), never skipped in silence
        if isinstance(failed_listing, FileNotFoundError):
            return  # gone between the listing of its parent and its own: nothing in it to check
        name = str(getattr(failed_listing, "filename", None) or "an unlistable folder")
        if getattr(failed_listing, "errno", None) == errno.EXDEV:
            mounts_left.append(name)  # row 1326: a mount below the data folder, not entered on purpose: said as that alone
            return
        overwrite_failures.append(name)
        unlisted_folders.append(name)

    unreached_files: set[str] = set()

    def _unreached(p: Path) -> None:  # an entry that cannot be looked at: its folder could be listed, not searched (mode r--)
        overwrite_failures.append(str(p))
        unreached_files.add(str(p))
        unlisted_folders.append(str(p.parent))

    # Row 332, Revision 3 (R797 (c)): the regular files whose overwrite failed (a read-only key file, a salt page whose write
    # failed). Counted in the report apart from a partial rewrite and a file it could not look at, each said under its own reason.
    failed_writes: list[str] = []

    def _off_drive(*, marker: bool = False) -> bool:
        """R812 (c): True when nothing more may be written on the drive: it was never reached, or it changed (or its identity could
        not be read) at this re-check or an earlier one, after the erase had written on it."""
        nonlocal drive_stopped, pinned
        if drive_absent or drive_stopped:
            return True
        if drive == "ok" and not _drive_same(hold, want_id, marker=marker):
            drive_stopped = True
            pinned = _pin_drive(base)  # before the lane pools and the panic's own pool close after the erase
            _LOG.error("CRYPTO-ERASE: the data drive changed during the erase; nothing more on it was erased")
        return drive_stopped

    def _track(p: Path, *, keyed: bool | Callable[[os.stat_result], bool], head_bytes: int | None = None, at: _At | None = None,
               capped: bool = True, zeros: bool = False) -> tuple[bool, bool | None, bool]:
        s, overwritten, w = (_shred(p, keyed=keyed, head_bytes=head_bytes, zeros=zeros, unreached=_unreached, capped=capped)
                             if at is None
                             else _shred(p, keyed=keyed, head_bytes=head_bytes, zeros=zeros, unreached=_unreached, at=at, capped=capped))
        if s and overwritten is False:  # None: not written because another name holds it (R839), said on its own line
            overwrite_failures.append(str(p))
            failed_writes.append(str(p))
        return s, overwritten, w

    def _track_key(p: Path, *, keyed: bool | Callable[[os.stat_result], bool], at: _At | None = None) -> tuple[bool, bool | None, bool]:
        return _track(p, keyed=keyed, at=at, capped=False)  # R797 (a): key material is written whole, never held to the reserve

    # R812 (c): the first write on the drive, and the serves' close, are next. Changed (or unreadable) since the probe: nothing on it is touched, the (a) case.
    if drive == "ok" and not _drive_same(hold, want_id, marker=True):
        drive_absent = drive_unidentified = True
        pinned = _pin_drive(base)
        paths = _off_drive_paths(paths, base)
        scope, app_only, keys_state, keys_foreign = {"broad": False, "reason": "drive_absent"}, False, "absent", False
        _LOG.error("CRYPTO-ERASE: the data drive changed before the erase wrote on it; nothing on it was erased")
    # The columnar serves are the same kind of thing: a PERSISTED one keeps the cache's derived key inside DuckDB for the life of
    # the process and goes on answering from a file step 3 is about to overwrite. Closed here, before a byte is touched and
    # without waiting (an erase is not held up behind a refresh): a serve in use is named and closed as soon as it is free.
    try:
        from src.scheduler.release import close_serves_for_cleared_key

        _serves = close_serves_for_cleared_key()
        if _serves.get("busy"):
            _LOG.warning("a columnar serve was in use during the erase; it is closed as soon as it is free: %s", _serves["busy"])
    except Exception as exc:  # noqa: BLE001 - an erase must never be blocked by bookkeeping
        log_failure(_LOG, "could not close the columnar serves before the erase", exc, level=logging.WARNING)

    # Was the corpus actually encrypted? Determines whether crypto-erase is the real
    # guarantee (encrypted) or degrades to header-overwrite (plaintext store -> the
    # optional full pass matters more; surfaced so the UI can recommend it).
    # R819 (1)-(3): "encrypted" only on positive evidence, never on a header that is not SQLite's: this process opened the very
    # file pinned here under a key. That is state the process already holds; the pin is the lstat the plaintext path takes
    # anyway, before anything of the store is opened, so nothing is opened, read or reordered for it. Everything else is unknown
    # and takes the plaintext path (R815 (3)'s note, fast destruction, unlink, then the body rewrite).
    main_db: Path | None = paths["main_db"]
    main_pin = _pin_file(_real(main_db)) if main_db is not None and not (drive_absent and _under(_real(main_db), base)) else None
    # Row 598 (R891): the verdict rests only on evidence that predates the erase's own actions. Where _keyed_evidence_kept was
    # asked, it has since kept the erase's OWN descriptor on this very file, and that descriptor would answer opened_with_key's
    # "a descriptor is held" test: a stale keyed identity on a reused inode would then read as "encrypted" and skip the body
    # rewrite. So its answer, taken before any descriptor of the erase's, is the only one asked; opened_with_key is asked here
    # only when it was not: the panic wipe (its pool is disposed only after the erase) and an erase whose drive is away with the
    # store kept elsewhere (no pool disposal). In both the erase holds nothing on the store by now, so only a descriptor that
    # predates the erase can meet the test.
    evidence = isinstance(main_pin, tuple) and (keyed_before == main_pin[:2] if keyed_asked else opened_with_key(main_pin[:2]))
    # Row 600 (R892): whatever the keyed evidence says, the file's own head, read now, vetoes it: SQLite's plaintext header (a
    # once-keyed identity reused by a plaintext store, whichever descriptor of this process happened to be open on it, or a file put
    # in the same slot after the evidence was taken where nothing pinned it: Windows), or a head that cannot be read here, sends the
    # store down the plaintext path, overwritten whole, and the report then says what the header shows.
    if evidence and main_db is not None and isinstance(main_pin, tuple) and _head_at_verdict(_real(main_db), main_pin) != "other":
        evidence = False
    # Row 617 (R905 as amended): and the store's own body must look encrypted. A plaintext store whose page 1 an earlier erase (or an
    # older build) destroyed and then left at its name has a head of noise, which the check above reads as "not SQLite's"; its body
    # still holds b-tree pages, text and free space. Unless every sampled window of the body looks like ciphertext, or on any read
    # error, the keyed evidence does not stand: the plaintext path, the body overwritten in full, the state "not established".
    if evidence and main_db is not None and isinstance(main_pin, tuple) and not _body_at_verdict(_real(main_db), main_pin):
        evidence = False
    encrypted: bool | None = True if isinstance(main_pin, tuple) and evidence else None
    # 1) Destroy the salt/header page of each encrypted DB, then its sidecars. Head-only
    #    on the main file = instant even for a 100 GB corpus; the salt is what matters.
    # The lane files join this loop rather than falling through to step 6: each is an
    # encrypted SQLCipher database with its OWN salt page, and head-only is what keeps
    # the erase instant at 100 GB (see ``_lane_dbs``).
    # R708. Every main file's salt page goes first, so no long WAL write delays them.
    # The sidecars follow, and the write-ahead log and the rollback journal are overwritten WHOLE: SQLCipher keeps the
    # 16-byte salt in plaintext at the start of page 1, and every committed change to page 1 leaves a copy of that page
    # in a WAL frame (or, in rollback mode, in the journal) at an offset far past this file's first 4 KiB. Measured on a
    # 20-commit WAL with checkpoints off: the salt sat in 21 places in the -wal, 20 of them beyond the 4 KiB the old
    # head-only pass destroyed, so the old erase left the salt readable for as long as the WAL's blocks survived. The
    # journal_size_limit (session.py) caps only the size the WAL is cut back to after a checkpoint, never its growth, so
    # this pass costs one sequential write of the WAL's size (usually a few MiB, at worst the hundreds of MiB a long
    # un-checkpointed write leaves) -- and it waits on nothing else. The -shm index
    # holds frame numbers and checksums, never page data, so its head is only zeroed (see pass 1).
    # THREE PASSES, so no checkpoint can carry the salt back into a file this step has already left. Pass 1 overwrites
    # the head of every main file, then (after the at-rest record, the coordinator's order for R828 (2)) the head of every -shm
    # (its header gone, no connection trusts the log index again, so none checkpoints), unlinking nothing. Pass 2 rewrites the
    # -wal and -journal whole. Pass 3 overwrites the main and
    # -shm heads once more and unlinks them, catching a checkpoint that was already copying page 1 home during pass 2.
    # A database reached through a link (a corpus kept on another drive and linked into place) is erased where it really
    # is: these are the app's own files, the one place a link is followed. Every other file is never written through one.
    dbs: list[Path] = []
    called: dict[Path, set[str]] = {}  # the app's own names for each real file
    for db in (main_db, paths["custody_db"], *paths.get("lane_dbs", ())):
        if db is not None:
            dbs.append(_real(db))
            called.setdefault(dbs[-1], set()).add(db.name)
    if drive_absent:
        dbs = [db for db in dbs if not _under(db, base)]  # R809: a store reached through a link into the absent drive is not touched
    head_ok: dict[Path, bool] = {}
    # Row 602 (R895): the encrypted verdict was taken on the pinned file (main_pin); its page 1 is written through a descriptor that
    # is that very file, by its own fstat, and first of all, as pass 1 would. Another file at the name since the verdict (a rename
    # over it) is never given only its first page: the store's state is then not established (None), so the file at the name takes
    # the plaintext path below, which finds it is not the pinned one and leaves it to the full overwrite of any other file.
    page1_pin = (main_pin[0], main_pin[1]) if isinstance(main_pin, tuple) else None
    pinned_main = _real(main_db) if encrypted is True and main_db is not None and page1_pin is not None else None
    page1_moved = False  # row 602: another file was found at the main database's name after its pinned page-1 write
    if pinned_main is not None and pinned_main in dbs and _present(pinned_main, _unreached):
        try:
            head_ok[pinned_main] = bool(_overwrite(pinned_main, keyed=True, head_bytes=_SQLCIPHER_PAGE1, pin=page1_pin))
        except _NotThePinned:
            _LOG.warning("CRYPTO-ERASE: the main database at its name was not the file judged encrypted; it is overwritten in full")
            encrypted = None
            pinned_main = None
    # R815 / R817: a main database KNOWN to be plaintext, in the data folder or outside it, has no salt to lose: it leaves the
    # passes below. Its identity is read now, before anything of it is opened (R802/R805); in pass 3's place each of its files is
    # opened no-follow, kept and unlinked (:func:`_open_and_unlink_plain`), and its contents are rewritten in full through the kept
    # handles at the very end of the erase, after every key, salt page and unlink (:func:`_rewrite_plain`).
    plain_main = _real(main_db) if (encrypted is not True and main_db is not None and main_pin not in (None, "absent")
                                    and _real(main_db) in dbs) else None
    plain_pin = main_pin if plain_main is not None else None
    plain_parts = {plain_main.with_name(plain_main.name + suffix) for suffix in _STORE_PARTS} if plain_main is not None else set()
    plain_rec: dict | None = None
    plain_took = False  # whether the plaintext path took the record beside its store (through the pinned folder)
    record_state: str | None = None  # R828 (2): what became of the app's at-rest record (None: no place to look for it)
    # Row 1610: a store kept apart from the library (the custody log, a lane) whose own header says it is NOT encrypted has no salt
    # to lose either: only its first page would go. Judged here, once the main database's key is gone; deleted below through a kept
    # handle, and its body rewritten at the very end, as the main database's is (:func:`_finish_separate`).
    separate: dict[Path, tuple[tuple, str]] = {}  # the file as pinned, and "plain" or "unknown"
    library = _real(main_db) if main_db is not None else None  # asked once: every name below is already a real one
    for db in dbs:
        if db == library or (drive_absent or _off_drive()) and _under(db, base):
            continue
        store_pin = _pin_file(db)
        if isinstance(store_pin, tuple) and _is_plaintext_store(db, store_pin, generation):
            separate[db] = (store_pin, "plain")
    by_handle = plaintext_body_rewrite_supported()  # Windows unlinks no open file: there the store keeps its name until it is overwritten
    separate_parts = {db.with_name(db.name + suffix) for db in separate for suffix in _STORE_PARTS} if by_handle else set()
    separate_recs: list[tuple[Path, dict]] = []
    own_path = plain_parts | separate_parts  # neither takes the passes of an encrypted store
    head_fds: dict[Path, int] = {}  # each encrypted-looking separate store's kept handle: its body is looked at once the keys are gone
    # The -shm head is written with ZEROS, never random bytes: it holds no page data, and a connection that rolls back
    # after the erase reads its frame count from that header and grows the mapped file toward it -- a random count grew
    # it toward 32 GiB in the security read; a zeroed header reads as "rebuild from the log", which is already noise.
    # Page 1 of every store first; each -shm head after the record (the coordinator's order for R828 (2), security reads row 400).
    for db in dbs:
        if db not in own_path and db not in head_ok and _present(db, _unreached):
            head_ok[db] = bool(_overwrite(db, keyed=True, head_bytes=_SQLCIPHER_PAGE1))
    # R826: the split corpus's segments, page 1 first, in the same pass, through the folder's handle (their logs after the record).
    _on_drive = not (drive_absent or _off_drive())
    _raws_before = _records_before(base, main_db) if _on_drive else []  # R840: read before any write, in memory only
    corpus_sweep: dict = (_corpus_open(base, generation, _raws_before if app_only else None, records=_raws_before)
                          if _on_drive
                          else {"state": "absent", "dfd": None, "files": [], "foreign": 0, "left": 0})
    main_unreached = plain_main is not None and plain_pin is not None and _under(plain_main, base) and _off_drive()
    plain_takes = plain_main is not None and plain_pin is not None and not main_unreached
    # R828 (2): the app's at-rest record is in the key-material pass on every path (CLI, HTTP, the locked app: all come here), and
    # is overwritten and unlinked right after the first pages and before the logs (the coordinator's order: microseconds, where a log
    # rewrite can be long and stopped), before any bulk work. Beside the store as configured
    # and beside where it really is. In the data folder it is the app's own file (step 6 would remove it anyway); outside it, only
    # beside an encrypted store or in the plaintext store's pinned folder (R820 (3): any other folder holds another store's record).
    # The data folder itself is always looked in (security reads, R828): with no main database configured, or its file gone, the
    # record there would otherwise go only with step 6's unlink, never overwritten.
    record_dirs: dict[Path, Path] = {}
    record_raws: list[bytes] = []  # R823 / R826: the records' bytes, in memory only, for the evidence of copies and segments
    if main_db is not None and not main_unreached:
        for m in dict.fromkeys((main_db, _real(main_db))):
            if not _under(m.parent, base) and not (encrypted is True
                                                   or plain_main is not None and _folder_is_pinned(m, plain_pin)):
                continue
            record_dirs.setdefault(m.parent, m)
    from src.database.at_rest_state import RECORD_NAME as _RECORD_NAME

    if not main_unreached:
        record_dirs.setdefault(base, base / "oo.db")
    plain_real = os.path.realpath(plain_main.parent) if plain_main is not None else None
    # The records of every folder but the plaintext store's, BEFORE its path (security and Opus reads of 0da0c37de, row 400): that
    # path rewrites a -wal whole, which can be long and can be stopped, and no other folder's record may wait behind it. A store of
    # unknown form taken by that path (it may prove to be SQLCipher) thus has its page 1 a few small record writes later, never a log
    # rewrite later: a deliberate trade, since its page 1 goes through the handle the path opens and keeps (security read a2c1c6e44). The folder
    # the plaintext path takes is told apart by its real path and left to that path (it takes its record right after page 1).
    for folder, m in record_dirs.items():
        if plain_takes and plain_real is not None and os.path.realpath(folder) == plain_real:
            continue
        if _under(folder, base) and (drive_absent or _off_drive()):
            continue  # R809 / R812: nothing on a drive that is not there, or that changed
        record_state = _worse_record(record_state, _drop_record_beside(m, record_raws))
    if plain_takes and plain_main is not None and plain_pin is not None:  # R812: else untouched
        plain_rec = _open_and_unlink_plain(plain_main, plain_pin, generation, missed)
        plain_took = "record_state" in plain_rec
        # R819 (4) / R820 (1): settled now, after the store's first page and log were destroyed through the kept handles. SQLite's
        # own header is "not encrypted", whatever any record says; "encrypted" needs another header AND the app's record naming this
        # very (device, inode); every other case is "could not be determined". Only "encrypted" skips the body rewrite.
        if plain_rec.get("header") == "sqlite":
            encrypted = False
        elif plain_rec.get("header") == "other" and plain_rec.get("record_ok") is True and plain_rec["touched"] \
                and _fast_destruction_complete(plain_rec) and plain_rec.get("body_keyed") is True:
            encrypted = True
            plain_rec["encrypted"] = True
            for _fd, kind, _ident, written, done in plain_rec.get("_held", []):
                ok = done or written > 0
                seen += 1
                wiped += 1 if ok and plain_rec["deleted"] else 0
                if kind == "head" and ok:
                    headers.append(plain_main.name)
                    head_reals.add(str(plain_main))
                elif not ok:
                    overwrite_failures.append(str(plain_main))
        plain_rec["form"] = "plain" if encrypted is False else "unknown"
        # R828 (2): taken right after the store's first page, through the pinned folder
        record_state = _worse_record(record_state, plain_rec.get("record_state"))
        if plain_rec.get("_record_raw"):
            record_raws.append(plain_rec.pop("_record_raw"))
    if plain_takes and plain_main is not None and not plain_took:
        # The plaintext store's folder, when its path did not take the record (it stopped before that step, or never ran): taken
        # now by path, a folder outside the data folder only while it is still the folder pinned before the erase (Opus read,
        # row 400); otherwise never written, but a record there is said as left, never as absent.
        folder_m = next((m for f, m in record_dirs.items() if os.path.realpath(f) == plain_real), None)
        if folder_m is not None and (_under(folder_m.parent, base) or _folder_is_pinned(folder_m, plain_pin)) \
                and not (_under(folder_m.parent, base) and (drive_absent or _off_drive())):
            record_state = _worse_record(record_state, _drop_record_beside(folder_m, record_raws))
        elif not (_under(plain_main.parent, base) and (drive_absent or _off_drive())) \
                and _kind(plain_main.parent / _RECORD_NAME) != "absent":  # R809 / R812: nothing looked at on a changed drive
            record_state = _worse_record(record_state, "left")
    if plain_rec is not None and not plain_rec["touched"] and plain_main is not None:
        # Not this store's file at that place: its own sidecars still get step 1's old treatment (a log whole, a log index's head
        # zeroed), counted as before, and the file at the path is never written; after the record (the coordinator's order).
        for suffix in ("-shm", "-wal", "-journal"):
            p = plain_main.with_name(plain_main.name + suffix)
            # R840: not tied to the store (its file is not the pinned one), so one with another name is never written; a log is left
            s, overwritten, w = _shred(p, keyed=False, refused=suffix != "-shm", head_bytes=_SQLCIPHER_PAGE1 if suffix == "-shm" else None,
                                       zeros=suffix == "-shm", unreached=_unreached, capped=False)  # R797 (a): a log holds salt copies
            seen += s
            wiped += w
            if s and overwritten is False:  # None: another name holds it (R839), said on its own line
                overwrite_failures.append(str(p))
                failed_writes.append(str(p))
        if _under(plain_main, base):
            plain_rec = None  # in the data folder, whatever is at the path is erased by step 6 like any other file
    # Each -shm head zeroed now (no page data, see above), after the record.
    for db in dbs:
        p = db.with_name(db.name + "-shm")
        if p not in own_path and _present(p, _unreached):
            head_ok[p] = _overwrite(p, keyed=False, head_bytes=_SQLCIPHER_PAGE1, zeros=True) is not False  # R839: a log index with another name is not the store's
    _corpus_logs(corpus_sweep)  # R826: the segments' logs whole, and every segment name unlinked, after the record
    # The logs, whole, only now: after every first page and the record (the coordinator's order for R828 (2)), since a log rewrite
    # can be long and can be stopped.
    for db in dbs:
        for suffix in ("-wal", "-journal"):
            p = db.with_name(db.name + suffix)
            if p in own_path:
                continue
            if _hold(p, whole=True, generation=generation) is False:
                missed.append(p.name)
            # R840 (security read of row 438): a log is the store's only when tied to it, which a log of an encrypted store cannot be
            # by its header here: one with another name is never written, and said as a possible copy left
            s, overwritten, w = _shred(p, keyed=False, refused=True, unreached=_unreached, capped=False)  # R797 (a): never held to the reserve
            seen += s
            wiped += w
            if s and overwritten is False:
                overwrite_failures.append(str(p))
                failed_writes.append(str(p))
    def _last_pass(db: Path, p: Path) -> None:
        """Pass 3 for one file: its head once more, then the unlink."""
        nonlocal seen, wiped, page1_moved
        was_kept = _hold(p, whole=False, generation=generation, kind="head" if p == db else "shm", linked_ok=p == db,
                         pin=page1_pin if p == pinned_main else None)
        if was_kept is False:
            missed.append(p.name)
        elif was_kept and p == db and p != library:
            head_fds[db] = _HELD[generation][-1][0]
        try:
            s, overwritten, w = _shred(p, keyed=p == db, head_bytes=_SQLCIPHER_PAGE1, zeros=p != db, unreached=_unreached,
                                       pin=page1_pin if p == pinned_main else None)
        except _NotThePinned:
            # Row 602 (security read): another file was put at the store's name after its page 1 was written through the pin.
            # The store itself is crypto-erased; the file now at the name is neither given a head-only write nor counted, and
            # is left at its name to the full overwrite of any other file (its identity is not the pin's, so not in salt_gone).
            _LOG.warning("CRYPTO-ERASE: another file was put at the main database's name during the erase; it is overwritten in full")
            page1_moved = True  # R895: the state is then said as not established, never "encrypted"
            return
        overwritten = overwritten and head_ok.get(p, True)
        seen += s
        wiped += w
        if s and overwritten is False:
            overwrite_failures.append(str(p))
            failed_writes.append(str(p))  # a salt page whose write failed (Revision 3)
        if s and overwritten and p == db:
            headers.append(db.name)
            head_reals.add(str(db))

    # Where no handle can be kept (Windows), a separate store keeps its name until its body has been looked at, after the keys.
    later: list[Path] = [] if by_handle else [db for db in dict.fromkeys(dbs) if db != library and db not in separate and db in head_ok]
    for db in dbs:
        for p in (db, db.with_name(db.name + "-shm")):
            if p in own_path or p in separate or p in later:
                continue
            _last_pass(db, p)

    if by_handle:
        for db, (store_pin, _form) in separate.items():
            # {"state": ...}: the app's record beside the stores was taken above
            off = _under(db, base) and _off_drive()
            rec = _untouched("drive") if off else _open_and_unlink_plain_at(db, store_pin, generation, missed, {"state": record_state})
            if not rec["touched"]:
                rec["form"] = _form
                if not off and _folder_is_pinned(db, store_pin):
                    # As for the main database that was not touched: its log index and its logs, by path; then its name all the same.
                    for suffix in ("-shm", "-wal", "-journal"):
                        p = db.with_name(db.name + suffix)
                        s, overwritten, w = _shred(p, keyed=False, refused=suffix != "-shm", zeros=suffix == "-shm", unreached=_unreached,
                                                   head_bytes=_SQLCIPHER_PAGE1 if suffix == "-shm" else None, capped=False)
                        seen += s
                        wiped += w
                        if s and overwritten is False:
                            overwrite_failures.append(str(p))
                            failed_writes.append(str(p))
                    _unlink_unwritable(db, store_pin, rec)
            separate_recs.append((db, rec))

    # Only for a store known to be encrypted: a plaintext body has no salt to lose, and is rewritten whole by step 6.
    # By identity (security read, row 387): the walk by handle names a file by a path whose real path may lead elsewhere after a swap.
    salt_gone: set[tuple[int, int]] = set()
    for db in dbs if encrypted is True else []:
        if not head_ok.get(db):
            continue
        if db == pinned_main and page1_pin is not None:
            # row 602: only while the pinned file is still at its name (its unlink failed): a freed identity is never kept here, and
            # whatever else is at the name now is never taken for it
            with contextlib.suppress(OSError):
                st = os.lstat(db)
                if (st.st_dev, st.st_ino) == page1_pin:
                    salt_gone.add(page1_pin)
            continue
        with contextlib.suppress(OSError):
            st = os.stat(db)  # the file, also where the database is configured through a link
            salt_gone.add((st.st_dev, st.st_ino))

    # Close every lane pool now that its salt is gone, and before step 5 drops the passphrase. A pooled SQLCipher connection holds
    # a derived key in memory and an open handle on its file: measured without the close, a connection this process already had
    # open went on serving PRE-ERASE rows from a file that had been randomised and unlinked, for as long as the process lived.
    # Not BEFORE step 1 (row 28): closing the last connection on a live file runs SQLite's write-back of its log, which for a
    # large lane is hundreds of MiB written while the salt is still on the disk. Closed here, the log index is zeroed and the log
    # is noise, so the close finds nothing to write back.
    try:
        from src.versioned.store import dispose_all as _dispose_lanes

        _off_drive()  # R812: changed since the last re-check: its lane connections are pinned first, never closed by this dispose
        _dispose_lanes()
    except Exception as exc:  # noqa: BLE001 - an erase must never be blocked by bookkeeping
        log_failure(_LOG, "could not dispose the lane engines after their salt pages", exc, level=logging.WARNING)

    # 2) Destroy on-disk key material (the scrypt wrap-salt lives inside these files).
    # Under the lock every key-file change of THIS process takes (src/custody/keyfile.py KEY_FILES_LOCK), held
    # until the keys folder is gone: a wrap in place that waited finds its file gone and writes nothing, and a
    # creation that waited finds no folder (OPEN_QUEUE item 41(c)). Before it, a wrap that had checked the file
    # put the destroyed key back under its name after this step. Held for the keys folder only, never for the
    # rest of step 6, which rewrites everything left (a wiki dump can take hours) while a signing request waits.
    keys_dir: Path = paths["keys_dir"]
    # R806 (5) never follows a ``keys`` that is a link; the app's own signers write THROUGH one (signing.py makes its folder with
    # exist_ok), so the app's keys may be where it points and are not destroyed here: said, and the result is never clean.
    keys_off = _off_drive(marker=True)  # R812 (c): before the key material, with the marker read once more
    keys_link = not keys_off and _kind(keys_dir) == "link"
    if keys_state == "unlisted":
        _unlisted(OSError(errno.EACCES, "could not list the keys folder", str(keys_dir)))
    with _key_files_lock():
        if keys_off:
            _s = _w = 0  # R809 / R812: the keys folder is on the drive that is not there, or that changed
        elif keys_foreign or app_only:  # R807 (3): in shared scope the app's key files are matched by exact name, never by suffix
            _s, _w = _destroy_app_keys_in_foreign(keys_dir, _track_key, keys_destroyed, _unlisted, _unreached)
        else:
            _s, _w = _destroy_keys_folder(keys_dir, _track_key, keys_destroyed, _unlisted, unreached=_unreached)
    seen += _s
    wiped += _w
    # 2b) Row 378 (coordinator on R837): Hugging Face's sign-in token files in the app's own Hugging Face homes are credentials,
    #    so they go here with the other secrets, never only in the slow step 6.
    hf_token_left: list[str] = []
    if not keys_off:
        _s, _w, hf_token_left = _hf_token_pass(base, walk_fd, shared=app_only, track=_track_key)
        seen += _s
        wiped += _w

    # 3) DuckDB cache header and its key-derivation sidecar (the cache's key is stretched from the passphrase and the
    #    salt in that sidecar, so with the sidecar destroyed the key is underivable even from the right passphrase;
    #    the cache is a derived copy, so this is defence-in-depth beside step 1 and the passphrase clearing in
    #    step 5 + the free-space scrub).
    store_dir: Path | None = paths["store_dir"]  # None: on a data drive that is not there (R809)
    if store_dir is not None and _under(store_dir, base) and _off_drive():
        store_dir = None  # R812 (c)
    for duck in [store_dir / name for name in _DUCK_FILES] if store_dir is not None else []:
        # R840: only the key-derivation sidecar holds the salt; the others with another name are not written (security read, row 438)
        _s, _overwritten, _w = _track(duck, keyed=duck.name == "analytics.duckdb.kdf", head_bytes=_SQLCIPHER_PAGE1)
        seen += _s
        wiped += _w

    # 4) anchors.db now inherits the corpus's own encryption state (audit finding
    #    L1, 2026-07-17 -- it used to be always-plaintext regardless of the corpus).
    #    A full overwrite destroys it either way (it is small, so this is cheap
    #    even though a head-only pass would already crypto-erase it if encrypted).
    # Its folder is asked about, never the name itself: that may be a link to a drive that does not answer.
    anchors_db = paths["anchors_db"] if paths["anchors_db"] is not None and not (
        _under(paths["anchors_db"].parent, base) and _off_drive()) else None
    book_link: str | None = None
    if anchors_db is not None and _kind(anchors_db) == "link":
        # The link goes, and nothing behind it is written: said as a file not overwritten, so the result is never a clean one.
        book_link = _link_text(anchors_db)
        overwrite_failures.append(str(anchors_db))
        failed_writes.append(str(anchors_db))
        seen += 1
        with contextlib.suppress(OSError):  # one that stays is seen by step 6
            os.unlink(anchors_db)
            wiped += 1
        anchors_db = None
    book_plain = anchors_db  # the book in its own place, or None (a link, or a drive that changed)
    anchors_seen, _anchors_overwritten, anchors_wiped = _track(anchors_db, keyed=False) if anchors_db is not None else (False, False, False)
    seen += anchors_seen
    wiped += anchors_wiped

    # 5) Clear the in-memory passphrase (never persisted) so the app holds no key. Only
    #    for the real default store — an explicit override dir must not mutate process
    #    state that belongs to a different (the live) corpus.
    passphrase_cleared = False
    if data_dir is None:
        from src.database.connect import set_passphrase

        try:
            set_passphrase(None)
        finally:
            # the store is gone by design, not vanished; this must never skip the overwrite below
            try:
                from src.config.kv_store import forget_stores

                forget_stores()
            except Exception:  # noqa: BLE001 - bookkeeping only; the wipe goes on
                pass
            try:
                from src.backup.staged_key import forget_all

                forget_all()  # an import's staged keys (R829 A): the app holds no key after an erase
            except Exception:  # noqa: BLE001 - bookkeeping only; the wipe goes on
                pass
        passphrase_cleared = True
        # Again, now the key is gone: the close above ran while the key was still held, so a persisted refresh that read it before
        # then, or recorded its store meanwhile, would go on serving the erased corpus's rows under its key (open-on-main row 85).
        # Never waits, like the first.
        try:
            from src.scheduler.release import close_serves_for_cleared_key

            _off_drive()  # R812: a serve on a changed drive is pinned first, never closed
            close_serves_for_cleared_key()
        except Exception as exc:  # noqa: BLE001 - an erase must never be blocked by bookkeeping
            log_failure(_LOG, "could not close the columnar serves after the key was cleared", exc, level=logging.WARNING)

    # Row 1610: the keys are gone. A separate store whose header was not SQLite's was taken for an encrypted one: its body says whether it
    # was (row 617's test, through the handle kept above). One that does not look encrypted is rewritten in full with the others.
    for db, fd in head_fds.items():
        with contextlib.suppress(OSError):
            st = os.fstat(fd)
            if st.st_size > _SQLCIPHER_PAGE1 and not _body_looks_keyed(fd):
                separate_recs.append((db, _separate_rec(db, fd, st, _SQLCIPHER_PAGE1)))
                if db.name in headers:
                    headers.remove(db.name)

    for db in later:
        if _under(db, base) and _off_drive():  # another drive may be at its path now: nothing more is written or removed there
            separate_recs.append((db, {**_untouched("drive"), "state": "first_page" if head_ok.get(db) else "not_overwritten"}))
            continue
        store_pin = _pin_file(db)
        with contextlib.suppress(OSError):
            if isinstance(store_pin, tuple) and os.lstat(db).st_size > _SQLCIPHER_PAGE1 and not _body_at_verdict(db, store_pin):
                separate[db] = (store_pin, "unknown")  # overwritten in full below, before step 6
                continue
        _last_pass(db, db)

    # Row 1613: only now what is behind a ``corpus`` link, on a drive that may not answer. The library parts there lose their first pages
    # and their logs after the keys, not before.
    if corpus_sweep.get("linked"):
        corpus_sweep = _linked_unreached(corpus_sweep) if _off_drive() else _linked_corpus(base / CORPUS_DIR, corpus_sweep)

    # 5a) Copies of an app database kept beside it under the app's own names (row 29): a retained pre-restore-<ts>.db snapshot,
    #    a repair's salvage and damaged copies, an encryption's in-progress copy. An encrypted one carries its database's salt in
    #    its first page, so its head goes now and it is unlinked, and step 6 never rewrites a corpus-sized body whole (hours).
    #    Looked for beside EVERY database, not only in the data folder: a corpus that DATABASE_URL keeps elsewhere has its copies
    #    there, where no walk of the data folder would reach them. A PLAINTEXT copy (the pre-encrypt snapshot by design, or any
    #    copy of a plaintext store) has no salt to lose: it is rewritten whole, after 5b, wherever it is.
    #    R823: head-only ONLY with evidence (a header that is not SQLite's AND the record entry its writer bound to this very file);
    #    every other database copy is rewritten in full and said as "overwritten", never counted in "Wiped n/n". By count and kind.
    copies_destroyed: dict[str, int] = {}
    copies_overwritten: dict[str, int] = {}
    copies_partially_overwritten: dict[str, int] = {}
    copies_not_overwritten: dict[str, int] = {}
    plain_copies: list[tuple[Path, int, tuple[int, int], int | None, bool]] = []
    # Copies the erase left at their names (refused: another name, or not openable; or a name that would not go): 5b and step 6
    # never write them by path (a second name would reach another file), as :func:`_left_by_erase` keeps the plaintext store's.
    copies_left: dict = {"_left": set()}
    # Copies the erase refused (another name, or not openable), or rewrote only in part: never written by path AND never unlinked,
    # so a plaintext body is never left in free blocks no later erase can find (security reads, row 402). By name.
    # Held by real path: the configured database may reach the data folder by another spelling (a link, ``..``) than the walks
    # use (security read, row 402).
    copies_kept_paths: set[str] = set()
    # Row 387 (security reads): by its name as spelled too. The walks by handle name a file by the data folder's path and the names
    # below it, whatever that path leads to now, so after a swap its real path may no longer match; the spelling still does. By
    # name only, never by identity: another name of the same file (an app file) is still rewritten under that name (row 402).
    copies_kept_names: set[Path] = set()

    def _keep_name(path: Path) -> None:
        copies_kept_paths.add(os.path.realpath(path))
        copies_kept_names.add(path)

    def _kept(path: Path) -> bool:
        return path in copies_kept_names or bool(copies_kept_paths) and os.path.realpath(path) in copies_kept_paths

    # A segment keeps its name until its outcome (:func:`_corpus_settle`): 5b and step 6 never write it by path either.
    copies_left["_left"].update(f["ident"] for f in corpus_sweep.get("files", []))
    copy_dirs: list[int] = []
    kept_folders: list[_KeptFolder] = []  # row 1623
    migration_copies: list[Path] = []
    migration_far: dict[str, bool] = {}
    copies_off = _off_drive()
    # Row 1497: an encryption leaves a plaintext copy beside the anchor book too, at the book's real place when it is reached through a
    # link. Only the copies are looked for there; the book itself is step 4's. Asked here, once the keys and the passphrase are gone,
    # and never waited for beyond :data:`_BOOK_ANSWER_S`: a drive that does not answer must not hold the erase.
    copied_dbs = list(dbs)
    if book_link is not None:
        book = _in_time(lambda: _book_place(book_link))
        if book is not None:
            copied_dbs.append(Path(book[0]))
        else:  # not looked in: said, never skipped in silence
            _unlisted(OSError(errno.ETIMEDOUT, "no answer", os.path.dirname(book_link)))
    elif book_plain is not None:
        copied_dbs.append(book_plain)
    if drive_absent:
        copied_dbs = [db for db in copied_dbs if not _under(db, base)]
    folders = list(dict.fromkeys([*([] if copies_off else [base]), *(db.parent for db in copied_dbs if not (copies_off and _under(db, base)))]))
    from src.safety.data_scope import data_folder_stems

    # Row 1623: the migration keeps its copy beside the name the library is opened by, which may be a link to it elsewhere.
    by_name = [main_db] if main_db is not None and not ((copies_off or drive_absent) and _under(main_db, base)) else []
    folders += [db.parent for db in by_name if db.parent not in folders]
    for folder in folders:
        folder_fd = _copy_folder(folder, _unlisted)
        if folder_fd is not None:
            copy_dirs.append(folder_fd)
        here = [(c, folder_fd) for c in _db_copies(folder, base, copied_dbs, _unlisted, dfd=folder_fd)]
        stems = {db.stem for db in (*copied_dbs, *by_name) if db.parent == folder} | (data_folder_stems() if folder == base else set())
        for k, files in _kept_copies(folder, stems, folder_fd, _unlisted, {f.ident for f in kept_folders}, migration_far):
            kept_folders.append(k)
            migration_copies += files
            here += [(c, k.dfd) for c in files]
        for p, cdfd in here:
            # A copy's log or journal, its index and its side file are part of the copy: only a shortfall is counted for them, so
            # a proven copy's log never makes the "could not be shown to be encrypted" sentence (Opus read, row 402).
            side = p.name.endswith(("-wal", "-journal"))
            if not p.name.endswith((".json", "-shm")):
                # R823: never a copy's name in the report or the log (count and kind only): a failure names its folder
                kind = _copy_kind(p.name)
                took = _copy_take(p, record_raws, generation, side=side, dfd=cdfd)
                if took["state"] == "absent":
                    continue
                if took["state"] == "refused":
                    # another name holds it, or it cannot be opened: never written, and never unlinked by any later step, so beside a
                    # store kept elsewhere the operator can still reach it (a data folder removed whole takes the name with it;
                    # security reads, row 402); never in "Wiped n/n" (R823)
                    copies_not_overwritten[kind] = copies_not_overwritten.get(kind, 0) + 1
                    overwrite_failures.append(str(p.parent))
                    # by its NAME only: its other name may be the app's own (the rebuild's kept link to a live lane file), which the
                    # later steps still reach under that name (security read, row 402)
                    _keep_name(p)
                    continue
                if not took["head_ok"]:
                    overwrite_failures.append(str(p.parent))
                if took["state"] == "plain":
                    plain_copies.append((p, took["fd"], took["ident"], cdfd, side))  # R797: page 1 now; the rest after 5b
                    continue
                seen += 1
                _let_go(took["fd"])
                gone = _unlink_same(p, took["ident"], cdfd)
                if not gone:
                    copies_left["_left"].add(took["ident"])  # its page 1 is gone; step 6 never rewrites it by path
                if took["head_ok"]:
                    copies_destroyed[kind] = copies_destroyed.get(kind, 0) + 1
                    wiped += 1 if gone else 0
                else:
                    copies_not_overwritten[kind] = copies_not_overwritten.get(kind, 0) + 1
                continue
            mode = _copy_mode(p)
            # Known by its name only, never positively (R839 as amended): another name keeps it unwritten, its own name removed.
            s, overwritten, w = _shred(
                p, keyed=False, head_bytes=None if mode == "whole" else _SQLCIPHER_PAGE1, zeros=mode == "zeros", unreached=_unreached,
                at=_At(cdfd, p.name) if cdfd is not None and p in migration_copies else None,  # row 1623: in the folder held, never by path
                # a copy's .json side file holds no salt: held to the reserve (R797 (b)); its logs go through _copy_take
            )
            seen += s
            wiped += w
            if s and overwritten is False:
                overwrite_failures.append(str(p.parent))
                failed_writes.append(str(p))  # Revision 3: said "not overwritten" unless it was a partial (Opus read of row 332)

    # 5b) Every OTHER file the erase will reach gets the same treatment now, unlinking nothing, before the slow step 6.
    #    Encrypted copies of the corpus can live there under names no list here can keep up with, each with the corpus's
    #    salt in its first page, and step 6 alone (a full overwrite, hours at corpus size) would leave them readable if the
    #    erase were stopped before it got there. Fail toward shredding more: no file is told apart by its contents (an
    #    encrypted page is indistinguishable from noise), so every regular file's head goes, a -wal or -journal is rewritten
    #    whole and a -shm head is zeroed. It runs AFTER the keys, the cache, the anchors and the passphrase (a large folder
    #    costs one write and sync per file, and nothing may delay those). An import's staged corpus and custody log are keyed
    #    (row 410-A: the member's own key, or a random one held only in memory), so this head is their salt too. NOT covered by
    #    it, stated: PLAINTEXT staging (public lane and file members, a reassembling archive, a member in the minutes between
    #    its extraction and its seal) has no salt to lose, and an encrypted member inside an archive sits past its head; both
    #    are destroyed only by step 6's full rewrite. A folder that cannot be listed is named as a
    #    failure. In a folder the app does not own, only the app's entries are reached.
    heads_elsewhere = 0
    # The marker is read once more here: 5b overwrites every file's head, the marker's too, so later re-checks compare the folder's
    # device, inode and file-system id only.
    roots = [] if _off_drive(marker=True) else _erase_roots(base, app_only=app_only, unlisted=_unlisted, unreached=_unreached,
                                                             dfd=walk_fd)
    # R826: a corpus folder holding items that are not the app's is left out of both walks (its segments went in the sweep).
    corpus_dir = base / CORPUS_DIR
    # Security reads (row 402): a segment the sweep refused to write (a link, a second name) keeps the folder out of the walks too,
    # or 5b and step 6 would write through it by path.
    corpus_kept = corpus_sweep.get("foreign", 0) > 0 or corpus_sweep.get("left", 0) > 0
    for p, at in _files_under(roots, base, _unlisted, skip={paths["keys_dir"], *([corpus_dir] if corpus_kept else []), *_shaped_skip(base, walk_fd)},
                              unreached=_unreached, base_fd=walk_fd):
        if _kind(p, _unreached, at) != "file":
            continue
        if _left_by_erase(plain_rec, p, at):
            continue  # a file of the plaintext store the erase left (refused to write, or its unlink failed): step 6 only removes it
        if _left_by_erase(copies_left, p, at) or _kept(p):
            continue  # a database copy the erase refused to write or could not unlink: never written by path
        name = p.name
        whole = name.endswith(("-wal", "-journal"))
        head = None if whole else _SQLCIPHER_PAGE1
        # R797 (a): a log, written whole here, holds copies of the salt page: never held to the disk reserve
        done = (_overwrite(p, keyed=False, head_bytes=head, zeros=name.endswith("-shm"), capped=not whole) if at is None
                else _overwrite(p, keyed=False, head_bytes=head, zeros=name.endswith("-shm"), at=at, capped=not whole))
        if done:
            heads_elsewhere += 1
        elif done is False:
            overwrite_failures.append(str(p))  # None: another name holds it (R839), never written; step 6 removes this name
            failed_writes.append(str(p))

    # R826: each segment settled now, after 5b: with evidence its page 1 was enough; without, its whole file is rewritten here.
    if not _off_drive():
        if not corpus_sweep.get("linked"):
            _corpus_settle(corpus_sweep, record_raws)
        elif corpus_sweep["files"] and not _behind_link(functools.partial(_corpus_settle, corpus_sweep, record_raws))[0]:
            corpus_sweep = _linked_unreached(corpus_sweep)  # row 1613
    still_open = [f for f in corpus_sweep.get("files", []) if f.get("path") is not None and not f.get("closed")]
    if still_open and os.name != "posix":  # row 1532 (Windows): no handle stays open on a file that keeps its name

        def _close_them() -> None:
            for f in still_open:
                _moving()
                f["closed"] = True
                _let_go(f["fd"])

        _behind_link(_close_them)
    # A segment rewritten only in part keeps its name for every later step too: never written by path, never unlinked (row 402).
    for f in corpus_sweep.get("files", []):
        if f["kind"] != "head" or f.get("state") not in ("partially_overwritten", "not_overwritten"):
            continue
        if f.get("path") is not None:
            continue  # behind the link, where no step goes by path; its real path is never asked for (row 1613)
        _keep_name(base / CORPUS_DIR / f.get("rel", f["name"]))
    if corpus_sweep.get("recovery_dfd") is not None:
        with contextlib.suppress(OSError):
            os.close(corpus_sweep["recovery_dfd"])  # R854: its copies' own handles stay with this wipe's kept descriptors (R789)
        corpus_sweep["recovery_dfd"] = None
        if corpus_sweep.get("dfd") is not None and corpus_sweep.get("recovery_ours"):
            with contextlib.suppress(OSError):
                os.rmdir(RECOVERY_DIR, dir_fd=corpus_sweep["dfd"])  # only when empty: what is left in it is not the app's
    if corpus_sweep.get("dfd") is not None:
        with contextlib.suppress(OSError):
            os.close(corpus_sweep["dfd"])  # the folder's handle; the files' own stay with this wipe's kept descriptors (R789)
        corpus_sweep["dfd"] = None
    # The plaintext copies found in 5a, rewritten whole and unlinked: in the data folder or beside a database kept elsewhere.
    copies_off_now = _off_drive()
    for c in plain_copies:
        if _under(c[0], base) and copies_off_now:
            _let_go(c[1])  # Windows: never a handle left open on a changed drive (security read, row 402)
    for p, fd, ident, cdfd, side in [c for c in plain_copies if not (_under(c[0], base) and copies_off_now)]:  # R812 (c)
        copy_state, gone = _rewrite_copy(p, fd, ident, cdfd, side=side)  # R823: never counted in "Wiped n/n"
        if not gone and copy_state == "overwritten":
            copies_left["_left"].add(ident)  # rewritten through its handle; step 6 only removes the name
        elif not gone:
            _keep_name(p)  # short of a full rewrite: its name kept
        if side and copy_state == "overwritten":
            continue  # a copy's log: part of its copy, counted only when it falls short
        into = {"overwritten": copies_overwritten, "partially_overwritten": copies_partially_overwritten}.get(
            copy_state, copies_not_overwritten)
        kind = _copy_kind(p.name)
        into[kind] = into.get(kind, 0) + 1
        if copy_state != "overwritten":
            overwrite_failures.append(str(p.parent))
    for cdfd in copy_dirs:
        with contextlib.suppress(OSError):
            os.close(cdfd)
    _kept_done(kept_folders)

    # 5c) Row 1238 (R1112): the app's log folder (``audit/``, in the install folder): every file the app writes in it, rotated ones
    #     included, overwritten whole and removed, by the same _track as the stores and with the same limits (a link removed and
    #     never written through, a file with another name not written, each said; anything not the app's left and named; a folder
    #     that is or holds the data folder, a filesystem root or the home folder never emptied; one inside the data folder erased
    #     here like any other; old blocks on SSD/flash/CoW media are not reached, and the free-space
    #     overwrite fills only the data folder's drive). AFTER the keys, the cache, the anchors, the passphrase and the copies' heads
    #     (a large log folder costs time and nothing may delay those), before the slow step 6. Its files are not in the data
    #     folder's counts: the folder has its own line. What is still there afterwards is named, never said to be gone.
    audit_logs: dict | None = None
    logs_dir: Path | None = None
    # step 6 takes the data folder whole (and so what a log folder inside it holds besides logs) only when it runs on it at all
    drive_off = off_drive_only or _off_drive()  # nothing under the data drive's path is touched then (R809, R812)
    data_whole = not app_only and not drive_absent and not drive_stopped
    try:
        logs_dir = Path(audit_dir) if audit_dir is not None else (_default_audit_dir() if data_dir is None else None)
        if logs_dir is not None:
            audit_logs = _erase_audit_logs(logs_dir, _track, _unlisted, data_base=base, data_whole=data_whole, drive_off=drive_off)
    except Exception as exc:  # noqa: BLE001 - the wipe goes on; the folder is named as not erased
        log_failure(_LOG, "could not erase the app's log folder", exc, level=logging.WARNING)
        audit_logs = _audit_not_reached(logs_dir if logs_dir is not None else _install_root() / "audit", "the step failed")
    if audit_dir is None and data_dir is None and audit_logs is not None:
        # Round 7 security read: a log folder moved with OO_AUDIT_DIR leaves the logs earlier versions wrote in the install
        # folder's audit/; that one is erased too, its lines folded into the same report by full path.
        audit_logs = _erase_earlier_audit_folder(audit_logs, logs_dir, _track, _unlisted, base, data_whole, drive_off)

    if not by_handle:  # row 1610 (Windows): after every key, and before the slow rest
        for db, (store_pin, form) in separate.items():
            rec = _untouched("drive") if _under(db, base) and _off_drive() else _overwrite_separate_by_path(db, store_pin, form, bool(head_ok.get(db)))
            separate_recs.append((db, rec))

    # 6) Overwrite + unlink everything else still under the data dir, then rmtree. The
    #    encrypted DBs/keys/anchors are already gone; remaining files are small side
    #    files, so a full overwrite here is cheap and complete (no 4 MiB cap — OO-02).
    #    THIS STEP REWRITES EVERY BYTE OF EVERY FILE IT FINDS. A future LARGE file under the data dir (a blob
    #    store, a dump kept inside it) must not fall through to here: give it its own step above that destroys what
    #    keys it and then only unlinks it, or the erase -- whose point is an imminent seizure -- runs for hours.
    #    In a folder the app does not own (R711): only the app's entries, each folder of ours removed, the data folder itself kept.
    # A folder the first-launch step marked on a drive (R86): forget its id first, or the
    # next start would wait for a drive that was erased on purpose, and the watchdog would
    # read the folder vanishing below as a disconnection.
    with contextlib.suppress(Exception):
        from src.safety.data_volume import configured_folder, forget_volume_id, recorded_elsewhere

        chosen = configured_folder()
        if not _off_drive() and chosen is not None and chosen.resolve() == base.resolve() and not recorded_elsewhere(base):
            forget_volume_id()  # R809: a drive that was not there keeps its id: its data still exists
            drive_forgotten = drive == "ok"  # R812 (b): never restored; said if the drive is then lost
    roots = [] if _off_drive() else _erase_roots(base, app_only=app_only, unlisted=_unlisted, unreached=_unreached, dfd=walk_fd)  # listed again: a file the app wrote since 5b is the app's too
    # R806: a foreign keys folder is left out of the walk (its app key files went in step 2), never followed when it is a link.
    # Row 378: a shaped folder is never walked whole (its entries that fit the app's shapes are roots of their own).
    for p, at in _files_under(roots, base, _unlisted, skip={*([keys_dir] if keys_foreign else []), *([corpus_dir] if corpus_kept else []),
                                                         *_shaped_skip(base, walk_fd)},
                              unreached=_unreached, base_fd=walk_fd):  # never follows a symlinked folder or a junction
        kind = _kind(p, _unreached, at)
        if kind in ("absent", "unreached"):
            continue  # gone already, or named as not overwritten (R798)
        if kind != "file":
            # A link is removed, never written through: its target may be anywhere, outside the data dir included.
            # A FIFO, socket or device is removed too: opening one to write would block or reach hardware.
            _unlink_at(p, at)
            continue
        gone_id = _identity_at(p, at) if salt_gone else None
        if gone_id is not None and gone_id in salt_gone:
            # A database of an encrypted store whose salt page step 1 destroyed but could not unlink (on Windows a pool still
            # open holds it, and Windows keeps no descriptor for the late pass): its head is overwritten once more, for a
            # commit that put page 1 back since, and its body, noise already, is not rewritten whole (hours at corpus size).
            # Row 602 (security read): through the identity just matched, so a file renamed in since is never given only its head;
            # it falls through to the full overwrite below.
            try:
                if not (_overwrite(p, keyed=True, head_bytes=_SQLCIPHER_PAGE1, pin=gone_id) if at is None
                        else _overwrite(p, keyed=True, head_bytes=_SQLCIPHER_PAGE1, at=at, pin=gone_id)):
                    overwrite_failures.append(str(p))
                    failed_writes.append(str(p))
                now_id = _identity_at(p, at)
                if now_id is None:
                    continue
                if now_id == gone_id:  # Opus read: the name is removed only while it still names the file just written
                    _unlink_at(p, at)
                    continue
                # a file renamed in after the head write falls through to the full overwrite below
            except _NotThePinned:
                pass
        if _left_by_erase(plain_rec, p, at):
            # R815 (2): a file of the plaintext store the erase left at its name (its unlink failed, or the erase refused to write
            # it: another file, another device, other names), known by its identity. Its own file is rewritten through the kept
            # handle; this name is only removed, never written by path (a hard link here may lead to a file that is not the
            # store's), never counted in "Wiped". Anything else at a store name (a new log written since) is erased as before.
            _unlink_at(p, at)
            continue
        if _kept(p):
            # Refused (another name, not openable) or rewritten only in part: never written by path, never counted in "Wiped"; in
            # the data folder its name goes now, as the folder's removal would take it, so it is never named among the items the
            # erase could not remove (R823; security read, row 402). Beside a store kept elsewhere no step reaches it: its name stays.
            # Trade-off, stated: in app-only scope a copy or segment rewritten only in part (the disk reserve, a failed write) loses
            # its name here too; the report counts it as short, and naming it would break R823 (security read, row 402).
            _unlink_at(p, at)
            continue
        if _left_by_erase(copies_left, p, at):
            # Security reads (row 402): a database copy whose name would not go after its page 1 or its rewrite: its name only is
            # removed with the folder, never written by path, never counted in "Wiped" (R823).
            _unlink_at(p, at)
            continue
        # R797 (a): a log (a holder may have written it again since 5b) is never held to the reserve, as in 5b and the watcher
        # (final-head security read, row 332)
        log = p.name.endswith(("-wal", "-journal"))
        # Row 625: a log index (-shm) whose unlink failed (Windows: anything holding it open) is written in zeros, as in steps 1 and
        # 5b: random bytes in its header read as a frame count that grows the mapped file toward 32 GiB for a connection still on it
        shm = p.name.endswith("-shm")
        _s, _overwritten, _w = (_track(p, keyed=False, capped=not log, zeros=shm) if at is None
                                else _track(p, keyed=False, at=at, capped=not log, zeros=shm))
        if p in plain_parts and plain_rec is not None:
            continue  # R815 (2): never counted in "Wiped"
        seen += _s
        wiped += _w
    left: dict[str, list[str]] = {"others": [], "common": [], "not_removed": []}
    retry_whole = False  # row 590: the erase was to remove the data folder whole (the branch below decides it, never re-read)
    removed_at_rmtree = False
    folder_moved = False
    kept_items = 0
    off_now = _off_drive()
    # Row 378 (R836, R837): the app's entries of each shaped folder go first, each folder emptied of them is removed, and each one
    # still there is measured again: what is left in it is not the app's (or was written under an older name), so the folder
    # stays, and with it the data folder, as R806 keeps keys.
    shaped_left: dict[str, dict] = {}
    if not off_now:
        _remove_shaped(roots, base, walk_fd)
        touched = {r.parent.name for r in roots if r != base and r.parent != base}
        shaped_left = _shaped_settle(base, walk_fd, shared=app_only, unlisted=_unlisted, touched=touched)
    shaped_keep = {base / f for f in shaped_left}
    shaped_items = sum(v["left"] for v in shaped_left.values())
    # one that holds nothing the erase may leave, and could be listed, is a removal that failed: said as that, never as "kept"
    shaped_failed = [f for f, v in shaped_left.items() if v["app_left"] or not (v["left"] or v.get("unlisted"))]
    if off_now:
        pass  # R809 / R812: nothing on the absent drive is removed, nor on one that changed during the erase
    elif app_only:
        _remove_app_folders([r for r in roots if r.parent == base], walk_fd)
        left = _left_entries(base, walk_fd, shaped=set(shaped_left))
        left["not_removed"] = sorted({*left["not_removed"], *shaped_failed})
        kept_items = len(left["others"]) + shaped_items
    elif keys_foreign and _kind(keys_dir) != "absent" or corpus_kept or shaped_keep:
        # R806 (2) / R826 / row 378: the data folder is kept because it holds items the app did not create (in keys, in corpus, or
        # in a shaped folder); every other entry of it goes.
        keep = {d for d, held in ((keys_dir, keys_foreign and _kind(keys_dir) != "absent"), (corpus_dir, corpus_kept)) if held} | shaped_keep
        _remove_app_folders([Path(e.path) for e in _listing(base, _unlisted, walk_fd) if Path(e.path) not in keep], walk_fd)
        kept_items = (_kept_in_keys(keys_dir) if keys_dir in keep else 0) + (corpus_sweep["foreign"] + corpus_sweep["left"] if corpus_kept else 0) + shaped_items
        # Kept ON PURPOSE for those only: anything else still there is a removal that failed, said as that (never hidden by "kept").
        left["not_removed"] = sorted({*(e.name for e in _listing(base, None, walk_fd) if Path(e.path) not in keep), *shaped_failed})
    else:
        retry_whole = True
        removed_at_rmtree = _remove_base(base, walk_fd)
        # security read (row 387): the folder the erase started on is still there, at no path it had: never "removed"
        folder_moved = not removed_at_rmtree and walk_fd is not None and _held_present(walk_fd) and not _same_folder(base, walk_fd)  # before any log line: one that makes it again then reads "came back", never "not removed"
    # Kept ON PURPOSE: in shared scope for the entries that are not the app's (R711), else for a keys folder that is not (R806).
    # R809: the drive went away while this erase ran: partially erased, the rest could not be checked (R797 / R798), never "removed".
    # A drive reclassified as not identified before the first write was never written on: that alone is said, never "lost" too.
    drive_lost = not drive_absent and (drive_stopped or _drive_lost(anchor))
    if drive_lost and not drive_stopped:
        pinned = _pin_drive(base)  # before the panic disposes its pool after the erase (src/safety/panic.py _dispose_after_erase)
    if drive_lost:
        # Its own sentence says what was left could not be checked (R798): never counted as a folder to make readable, which a
        # drive that is not there cannot be.
        _LOG.error("CRYPTO-ERASE: the data drive disconnected during the erase; it was only partially erased")
    kept_foreign = not drive_absent and not drive_stopped and _present(base) and (
        bool(kept_items) if app_only else keys_foreign and _kind(keys_dir) != "absent" or corpus_kept or bool(shaped_keep))
    # An app key or private copy still in a kept keys folder (its unlink failed), or a ``.pending`` that is a link the app's
    # copies may have gone through: never hidden by "kept", said as such (R806 / R807; the delta security reads). A count in the
    # report; the app's own names only in the log's count, never an operator's.
    keys_left = _app_keys_left(keys_dir) if (kept_foreign or app_only) and not drive_absent and not drive_stopped else []

    # R817 (2) / R818 (b): the plaintext store's body is rewritten through its kept handles only after the app's own pool on it is
    # closed (:func:`finish_plaintext_rewrite`, called by the panic after its pool closes, and by :func:`quick_crypto_erase`); on
    # its drive only while that drive is the one the erase began on (R812). Never counted in files_wiped/files_seen (R815 (2)).
    plaintext_store = None
    if plain_rec is not None and not plain_rec.get("encrypted"):  # R820 (1): an encrypted verdict is never rewritten or "plaintext"
        plaintext_store = _plain_public(plain_rec)
        _PLAIN_PENDING[generation] = (plain_rec, not (_under(plain_main, base) and (drive_absent or drive_stopped or drive_lost)),
                                      sorted(str(p) for p in plain_parts))
    _SEPARATE_PENDING[generation] = [
        (db.name, rec, not (_under(db, base) and (drive_absent or drive_stopped or drive_lost)),
         [str(db.with_name(db.name + suffix)) for suffix in _STORE_PARTS], called.get(db, set())) for db, rec in separate_recs]
    _LAST_ERASE_SEPARATE = bool(separate_recs)
    segments = _corpus_report(corpus_sweep)
    segments_short = segments["partially_overwritten"] + segments["not_overwritten"] + segments["left"] + (
        1 if corpus_sweep.get("state") == "unreached" else 0)
    if segments_short:
        overwrite_failures.append(str(base / CORPUS_DIR))  # never clean: the count says how many, the folder is named in this report
    overwrite_failures[:] = list(dict.fromkeys(overwrite_failures))  # a file failing in two steps is named once
    unlisted_folders[:] = list(dict.fromkeys(unlisted_folders))  # 5b and 6 walk the same folders
    # the keys and corpus folders go by the app's own names even when mounted, so no walk names a mount there: named here
    mounted = [] if off_now else sorted(str(m) for m in _mounts_below(base) if m.relative_to(base).parts[0] in ("keys", CORPUS_DIR))
    if not off_now and corpus_sweep.get("linked") and _kind(corpus_dir) != "absent":
        mounted.append(str(corpus_dir))  # row 1532: the link stays, with whatever behind it was not this library's by a record
    mounts_left[:] = dict.fromkeys([*mounts_left, *mounted])
    if mounts_left:
        _LOG.error("CRYPTO-ERASE: did not remove %d folder(s) or file(s) mounted inside the data folder from another place; the erase "
                   "may be incomplete", len(mounts_left))
    # The log names no path whole (R734/R736): each is written as its role, and one that cannot be read as such is withheld.
    if unlisted_folders:
        _LOG.error(
            "CRYPTO-ERASE: could not check %d folder(s) it could not list; the erase may be incomplete: %s",
            len(unlisted_folders),
            _masked(unlisted_folders, base),
        )
    if keys_left:
        _LOG.error("CRYPTO-ERASE: %d of the app's own key files could not be removed from the keys folder; the erase may be incomplete",
                   len(keys_left))
    if keys_link:
        _LOG.error("CRYPTO-ERASE: the keys folder is a link, which the erase never follows: the app's key files may be where it points "
                   "and were not destroyed; the erase may be incomplete")
    if overwrite_failures:
        _LOG.error(
            "CRYPTO-ERASE: %d file(s) could NOT be overwritten (only unlinked, if that): %s",
            len(overwrite_failures),
            _masked(overwrite_failures, base),
        )
    # R820 (6): the guarantee only for "encrypted"; a store whose first page (its salt) could not be overwritten keeps its key on the
    # disk, so neither the result nor the free-space scrub after it may say that nothing opens without the passphrase (security reads, row 396).
    corpus_encryption = (None if main_pin in (None, "absent") or main_unreached
                         else "not_encrypted" if encrypted is False else "unknown" if encrypted is None or page1_moved
                         else "encrypted" if main_db is not None and str(_real(main_db)) in head_reals else "encrypted_key_left")
    guaranteed: bool | None = encrypted if encrypted is not True or corpus_encryption in ("encrypted", None) else None
    _LAST_ERASE_ENCRYPTED = guaranteed
    _LOG.warning(
        "CRYPTO-ERASE executed on %s (encrypted=%s, %d/%d files, %d headers, %d keys, "
        "%d overwrite failures)",
        _masked([str(base)], base)[0],
        None if page1_moved else encrypted,  # row 602: the log says what the report says
        wiped,
        seen,
        len(headers),
        len(keys_destroyed),
        len(overwrite_failures),
    )
    link_counts = _link_counts(links)
    # Row 1623: looked for once more at the very end, so that one a later step took is not named
    # (nothing is asked of a data drive that is not there).
    asked = [p for p in migration_copies if not ((drive_absent or drive_lost) and _under(p, base))]
    # One behind a link has gone only if this erase took it (its real folder was the library's own, or is inside the data folder and on its
    # drive): on another drive, "not there" may be a drive that went away. Without an answer it is named.
    def _far_left() -> list[str]:
        took = {os.path.normcase(os.path.realpath(p) + end) for p in migration_copies for end in ("", ".partial")}  # a second name went first
        inside = os.path.join(os.path.normcase(os.path.realpath(base)), "")
        return [f for f, away in migration_far.items()
                if os.path.lexists(f) or not (os.path.normcase(f) in took or not away and os.path.normcase(f).startswith(inside))]

    far_now = _in_time(_far_left) if migration_far else []
    migration_left = list(dict.fromkeys([*(str(p.parent) for p in asked if _present(p)), *(os.path.dirname(f) for f in (migration_far if far_now is None else far_now))]))
    # R797 (c) / Revision 3 (row 332): each file said once, under its own reason: a partial rewrite, a file it could not look at
    # (an unlisted folder's), or one it could not overwrite at all.
    partial_paths = {e[0] for e in partials}
    failed_only = [f for f in dict.fromkeys(failed_writes) if f not in partial_paths and f not in unreached_files]
    shorts = {"partially_overwritten": len(partial_paths), "not_overwritten": len(failed_only)}
    # Row 622: every sentence of the limit that is not the closing note, kept on the report so that the holder check adds its
    # own sentence beside them and never replaces them (on Windows the holder is never "none", R805). [0] is said before the
    # incomplete-rewrite sentences, [1] after them.
    limit_detail = [
        (_RECORD_LEFT_SENTENCE + " " if record_state == "left" else "")
        + (_COPIES_SHORT_SENTENCE.format(n=sum(copies_partially_overwritten.values()) + sum(copies_not_overwritten.values())) + " "
           if copies_partially_overwritten or copies_not_overwritten else "")
        + (_COPIES_OVERWRITTEN_SENTENCE.format(n=sum(copies_overwritten.values())) + " " if copies_overwritten else "")
        + (_SEGMENTS_SHORT_SENTENCE.format(n=segments_short) + " " if segments_short else "")
        + (_SEGMENTS_OVERWRITTEN_SENTENCE.format(n=segments["overwritten"]) + " " if segments["overwritten"] else "")
        + (_SEPARATE_STORES_SENTENCE.format(n=len(separate_recs)) + " " if separate_recs else ""),
        (_KEYS_LEFT_SENTENCE + " " if keys_left else "")
        + (_HF_TOKEN_LEFT_SENTENCE.format(folders=", ".join(hf_token_left)) + " " if hf_token_left else "")
        + (_LINKED_REFUSED_SENTENCE.format(n=link_counts["refused"]) + " " if link_counts["refused"] else "")
        + (_LINKED_KEYS_SENTENCE.format(n=link_counts["keys"]) + " " if link_counts["keys"] else "")
        + (_LINKED_LEFT_SENTENCE.format(n=link_counts["left"]) + " " if link_counts["left"] else "")
        + (_LINKED_WRITTEN_SENTENCE.format(n=link_counts["written"]) + " " if link_counts["written"] else "")
        + (_SHAPED_LEFT_SENTENCE.format(folders=", ".join(f for f, v in shaped_left.items() if v["left"]), n=shaped_items) + " "
           if shaped_items else "")
        + (_MOUNTS_LEFT_SENTENCE.format(n=len(mounts_left)) + " " if mounts_left else "")
        + (migration_copy_sentence({"migration_copy_left": migration_left}) + " " if migration_left else "")
        + (_NOT_REMOVED_SENTENCE + " " if kept_foreign and left["not_removed"] else ""),
    ]
    if _open_names_stay() and not off_now and not drive_lost and not drive_absent and not folder_moved:
        # Row 590: what this erase meant to remove and a handle of its own may have kept (Windows unlinks no open file): the whole
        # folder, or only the app's names it could not remove; retried once its pool and its kept descriptors are closed. A shaped
        # folder is never among them (it may hold the operator's own files: row 378 removes it only entry by entry), and the
        # folder's identity is kept so that a different folder at the same path later (a sync client, another drive) is left alone.
        # The names are listed here, as the erase returns, not at the removal above: what is recorded is what is in the folder
        # at this moment, so an entry that arrived between the folder's removal and this listing is recorded too and goes with
        # the retry; one that arrives after this listing (a sync client, the operator) is never removed.
        names = sorted(e.name for e in _listing(base, None)) if retry_whole and _kind(base) == "dir" else \
            [n for n in left["not_removed"] if n not in shaped_left]
        # after the merge onto row 602: each entry is recorded by its own identity, and only that entry is removed later
        retry_entry = _retry_entry(base, whole=retry_whole, names=names)
        if retry_entry is not None:
            _RETRY_NAMES[generation] = retry_entry
    return {
        "phase": "crypto-erase",
        "data_dir": str(base),
        "files_seen": seen,
        "files_wiped": wiped,
        "headers_destroyed": headers,
        "other_heads_destroyed": heads_elsewhere,
        "keys_destroyed": keys_destroyed,
        "overwrite_failures": overwrite_failures,
        # Row 1238 (R1112): the app's log folder, apart from files_seen / files_wiped: files overwritten and removed of files seen,
        # and by name what was removed without being written and what is still there; None when no log folder was in scope (an
        # explicit data_dir without audit_dir).
        "audit_logs": audit_logs,
        "passphrase_cleared": passphrase_cleared,
        "encrypted_corpus": None if page1_moved else encrypted,  # row 602 (R895): not established
        # R819 (4): the three states said in words (CORPUS_ENCRYPTION), on the CLI and in the HTTP answer.
        # None when the erase found no main database to judge (none configured, out of reach, or nothing at its place).
        "corpus_encryption": corpus_encryption,
        # R815 / R817: the plaintext main database, in the data folder or outside it (None when there is none): never counted above.
        "plaintext_store": plaintext_store,
        # Row 1610: by file name, each store kept apart from the library that was not shown to be encrypted (a file count above may hold it)
        "separate_stores": _separate_public(_SEPARATE_PENDING[generation]),
        "copies_destroyed": copies_destroyed,  # R823: by kind, head-only on evidence (and their side files), never a name
        "copies_overwritten": copies_overwritten,  # rewritten in full: never said as destroyed, never in "Wiped n/n"
        # R826: the split corpus (<data>/corpus), by count only: "corpus" is "destroyed" only when every file had evidence
        "corpus_segments": segments,
        "copies_partially_overwritten": copies_partially_overwritten,
        "copies_not_overwritten": copies_not_overwritten,
        # R711: "data-folder" removes the folder whole; "app-only" reached only the app's own entries in a folder it does not
        # own. Names only, never read: ``left_untouched`` the entries that are not the app's, ``left_common_names`` the app's
        # common names left because they may be the operator's, ``not_removed`` the app's own whose removal failed.
        "scope": "app-only" if app_only else "data-folder",
        "scope_reason": scope["reason"],
        "left_untouched": left["others"],
        "left_common_names": left["common"],
        "not_removed": left["not_removed"],
        "removed": not drive_absent and not drive_lost and not _present(base) and not folder_moved,
        # R809: the marked drive was not there (nothing on it touched; the counts above are what was erased elsewhere), or it went
        # away during the erase. Either is a failure state: never "removed", never clean.
        "drive_absent": drive_absent,
        "drive_returned": drive_returned,  # row 388: the drive is there now and was left whole (off_drive_only)
        "drive_unidentified": drive_absent and drive_unidentified,  # R812 (a)
        "drive_lost": drive_lost,
        "drive_forgotten": drive_lost and drive_forgotten,  # R812 (b)
        # R812 (decision 1): connections on the drive kept open until the app closes (-1: could not tell), and so its key in memory.
        "drive_connections_kept": pinned if (drive_absent or drive_lost) else 0,
        "drive_key_in_memory": (drive_absent or drive_lost) and pinned != 0,
        "removed_at_rmtree": removed_at_rmtree,
        **({"folder_moved": True} if folder_moved else {}),
        # R806 (4): the folder was kept ON PURPOSE because it holds items the app did not create (a count, never their names), so
        # the report says "folder kept because it holds items the app did not create", never "could not be removed" or "destroyed".
        "keys_folder": keys_state,
        "folder_kept_foreign": kept_foreign,
        "kept_items": kept_items,
        # Row 378 (R836 Q2): the shaped folders still there, each with how many entries in it are not the app's (a count, never a
        # name); their sum is part of kept_items. Any one makes the result say the erase of the data folder is not complete.
        "shaped_left": {f: v["left"] for f, v in shaped_left.items() if not off_now},
        # Row 378: each Hugging Face home (the app's folder names) where a sign-in token file may remain: seen and not taken (a
        # folder that is not the app's), or not overwritten and removed. Said in plain words: revoke it in the Hugging Face account.
        "hf_token_left": hf_token_left,
        # R839 / R840 (row 438): files with another name elsewhere, each once by identity, counts only: ``written`` the app's own,
        # overwritten all the same; ``left`` not written, only this name removed (contents may remain under the other); ``refused``
        # possibly the app's corpus data, not positively known, so left whole. ``left`` or ``refused`` makes the result not clean.
        "linked_files": link_counts,
        "keys_link": keys_link,
        "keys_left": len(keys_left),
        # R828 (2): the app's at-rest record: "destroyed" (overwritten and unlinked in the key-material pass), "left" (either
        # failed: "key material may remain", never clean), "absent" (none there), None (no place to look for it).
        "at_rest_record": record_state,
        # Plan on the keys_left string: which of the APP's files were left, by the app's own exact names (relative to keys), so a
        # shared keys folder never leaves the operator guessing; never any other entry of it.
        "keys_left_names": [n.removeprefix("keys/") for n in keys_left],
        # R798: a count, the paths stay in overwrite_failures (this report, never a log); any one makes the result not clean.
        "unlisted_folders": len(unlisted_folders),
        # Row 1326: what is mounted inside the data folder from another place, not removed and named here (never in a log); any one
        # makes the result not clean.
        "mounts_left": mounts_left,
        "migration_copy_left": migration_left,  # row 1623: the folder of each, by its path
        # R797 (c), row 332: the files a whole rewrite stopped short on (disk reserve, error), as bytes done of bytes known; each
        # is in overwrite_failures too, and any one makes the result "may be incomplete".
        "partially_overwritten": shorts["partially_overwritten"],
        "partial_bytes_done": sum(w for w, _t in {e[0]: (e[1], e[2]) for e in partials}.values()),  # each file once (its last pass)
        "partial_bytes_known": sum(t for _w, t in {e[0]: (e[1], e[2]) for e in partials}.values()),
        # Revision 3: the files it could not overwrite, other than a partial rewrite or a file it could not look at; any one makes
        # the result "may be incomplete".
        "not_overwritten": shorts["not_overwritten"],
        # R805 (a): this process's own connections on the store still open when the erase ran (None: could not tell).
        "own_connections_open": own_open,
        # Row 622: the limit's own sentences apart from its closing note, for finish_holder_check to keep (see limit_detail above).
        "limit_detail": limit_detail,
        # R809: no reassurance at all for a drive that was not there (its keys are on it: nothing erased here makes it unreadable),
        # and none for one that went away during the erase.
        "limit": _drive_failure_sentence({"drive_absent": drive_absent, "drive_unidentified": drive_unidentified,
                                          "drive_key_in_memory": pinned != 0}) if drive_absent
        else _drive_failure_sentence({"drive_lost": True, "drive_forgotten": drive_forgotten, "drive_key_in_memory": pinned != 0})
        + _DEFENCE_TAIL if drive_lost
        else limit_detail[0] + _incomplete_sentences(shorts) + limit_detail[1]
        + (_LIMIT_NOTE_UNLISTED + ("" if guaranteed is True else " " + _plain_sentence(guaranteed)) if unlisted_folders
           # R828 (2): with the record left, the clean guarantee is never said beside "key material may remain"; row 378: nor beside
           # "the erase of the data folder is not complete" or a sign-in token that may remain
           else _DEFENCE_TAIL.lstrip() if (record_state == "left" or separate_recs or shaped_items or mounts_left or migration_left or hf_token_left or link_counts["left"]
                                           or (audit_logs is not None and (audit_logs["left"] or audit_logs["removed_not_overwritten"]))
                                           or link_counts["refused"] or link_counts["keys"] or any(shorts.values()))
           and guaranteed is True
           else _clean_note(guaranteed)),
    }


#: R797 / R805 (c)3: what the free-space scrub always leaves free, so it never fills to zero a drive the operator shares with other data.
_DISK_RESERVE = 64 * 1024 * 1024
#: The prefix of the scrub's private folder (also an app-owned name in ``data_scope``).
_SCRUB_PREFIX = ".oo_scrub_"


def _free_bytes(folder: Path) -> int | None:
    try:
        return shutil.disk_usage(folder).free
    except OSError:
        return None


#: Row 1627: how long the free-space scrub waits for the erase to let go of the files it deleted: past the late pass (15 s) and the
#: bounded rewrites around it.
_HELD_WAIT_S = 45.0
_HELD_STEP_S = 0.25


def _wait_for_held(base: Path) -> int:
    """Wait until this process holds none of the library files the erase deleted (:func:`_still_open`), then have the file system write
    out what it freed (ext4 gives freed blocks out again only after that). Returns how many are still held after :data:`_HELD_WAIT_S`.
    Never raises."""
    from src.database.connect import let_go_of_idle_readers
    from src.safety.panic import close_returned

    until = time.monotonic() + _HELD_WAIT_S
    while True:
        if not held_count():  # the wipe's own late pass is over, or writing its last bytes: it holds the lock until they are written
            if _HELD_LOCK.acquire(timeout=max(0.0, until - time.monotonic())):
                _HELD_LOCK.release()
            # Always, not only when a file is seen open: on macOS nothing tells of these two.
            close_returned()
            let_go_of_idle_readers()
        left = _still_open(base)
        if not left or time.monotonic() >= until:
            break
        time.sleep(_HELD_STEP_S)
    _sync_disks()
    return left


def _still_open(base: Path) -> int:
    """How many deleted library files (of the data folder, or the library itself when it was kept elsewhere) this process still holds open: the descriptors the erase keeps for its late pass,
    and, where the system can be asked (Linux), a connection that a request had in use when the pool was closed, and the descriptor the
    app's own readers keep on the library (R789). The blocks of the whole library are not free before each is closed."""
    kept = held_count()
    here: tuple[str, ...] = (os.path.realpath(base) + os.sep,)
    own = 0
    if _LIBRARY_PLACE is not None:
        here += (_LIBRARY_PLACE[0],)
    try:
        for fd in os.listdir("/proc/self/fd"):
            with contextlib.suppress(OSError):  # closed since the list was read
                name = os.readlink("/proc/self/fd/" + fd)
                if name.endswith(" (deleted)") and name.startswith(here) and (
                        name.startswith(here[1:]) or re.search(r"\.(db|duckdb)\b", os.path.basename(name))):
                    own += 1
    except OSError:  # not Linux: only the kept ones are known
        own = 0
    return max(kept, own)


#: The flush asks every mounted file system, and one that does not answer must not hold the overwrite for good.
_SYNC_WAIT_S = 60.0


def _sync_disks() -> None:
    sync = getattr(os, "sync", None)  # not on Windows
    if sync is not None:
        flush = threading.Thread(target=sync, name="oo-erase-flush", daemon=True)
        flush.start()
        flush.join(_SYNC_WAIT_S)


def _fill_free_space(path: Path, cap: int | None) -> int:
    """Write random data to ``path`` until the volume has only :data:`_DISK_RESERVE` free (or ``cap`` bytes, a
    test-only bound), fsync, and return the bytes written. Best-effort; a volume whose free space cannot be read is not written."""
    written = 0
    try:
        with open(path, "wb", buffering=0) as f:
            while cap is None or written < cap:
                n = _CHUNK if cap is None else min(_CHUNK, cap - written)
                free = _free_bytes(path.parent)
                if free is None:
                    break
                n = min(n, free - _DISK_RESERVE)  # R805 (c)3: never past the reserve
                if n <= 0:
                    break
                try:
                    f.write(os.urandom(n))
                except OSError:
                    break  # ENOSPC: the volume is full -> this pass is done
                written += n
            with contextlib.suppress(OSError):
                f.flush()
                os.fsync(f.fileno())
    except OSError:
        pass
    return written


def _is_real_dir(p: Path) -> bool:
    """A folder itself, never a link to one (lstat; a Windows junction is a link here too)."""
    try:
        st = os.lstat(p)
    except OSError:
        return False
    junction = getattr(os.path, "isjunction", None)
    return stat.S_ISDIR(st.st_mode) and not (junction is not None and junction(p))


def _real_own_folder(p: Path) -> bool:
    """R799's conditions: a real folder (never a link), this user's own where that can be asked."""
    if not _is_real_dir(p):
        return False
    getuid = getattr(os, "getuid", None)
    try:
        return getuid is None or os.lstat(p).st_uid == getuid()
    except OSError:
        return False


def _sweep_crash_left_scrubs(where: Path) -> None:
    """R805 (c)2: a scrub folder a crash left in ``where`` (app prefix, a real folder, this user's own) is removed; nothing else."""
    try:
        names = [e.name for e in os.scandir(where) if e.name.startswith(_SCRUB_PREFIX)]
    except OSError:
        return
    for name in names:
        p = where / name
        if _real_own_folder(p):
            shutil.rmtree(p, ignore_errors=True)


#: Why the free space was not overwritten (R805 (c)1/2; R798 style: "could not", never a success). The UI words each ×12.
SCRUB_NOT_DONE = ("other_drive", "drive_unread", "no_folder", "nothing_written", "drive_absent")


def full_secure_erase(
    passes: int = 1, *, base_dir: Path | None = None, _cap_bytes: int | None = None
) -> dict:
    """The free-space scrub of the corpus volume, offered after the panic erase.

    Run AFTER ``quick_crypto_erase`` (which already unlinked the files): fills the
    volume's free space with random data ``passes`` times so the freed ciphertext
    blocks are overwritten, always leaving :data:`_DISK_RESERVE` free. ``passes`` must be 1, 3, or 8 (Single/Triple/Octuple).
    ``base_dir`` chooses where the fill files land (defaults to the data dir, i.e.
    the corpus volume). ``_cap_bytes`` is a TEST-ONLY per-pass byte cap so the suite
    never has to fill a real disk.

    R802/R805 (c): the erased data folder is never made again. The fill files go in a private folder (``mkdtemp``, mode 0700) made in
    the data folder while it is there (a folder the erase kept), else in the nearest folder above it that is there, and only on the
    drive that held the data folder (its device, read when the erase latched it); never through a link. When no such folder can be
    used, the free space is NOT overwritten and ``scrub_not_done`` says why. The private folder is removed on every way out, and a
    crash-left one only under R799's conditions. ``scrub_folder`` is the folder it was made in, shown to the operator.

    Row 1627: the erase keeps descriptors on the files it deleted for a while (``panic._LATE_RESCRUB_S``), and a request may still use a
    connection. The blocks of those files are not free until they are let go: this waits for that first (:func:`_wait_for_held`). ``files_still_open`` is how many were still held when it
    wrote (0: none)."""
    if passes not in _ALLOWED_PASSES:
        raise ValueError(f"passes must be one of {_ALLOWED_PASSES}, got {passes!r}")

    from src.paths import data_dir_path, erase_owned, erased_device, erased_folder_of

    if base_dir is not None:
        base = Path(base_dir)
    else:
        from src.paths import data_dir

        # R802: the folder the panic erase latched is never made again, so it is named, not asked for.
        base = data_dir_path() if erased_folder_of(data_dir_path()) else data_dir()
    latched = erased_folder_of(base)
    # R809: the marked data drive is not there, or another drive is at its place: nothing is written at its path (the fill files
    # would land on whatever disk is there, never on the erased data), and nothing says the corpus was erased.
    # Row 1627: the wait comes first, so that the drive and the folder are looked at right before the first write, never 45 s earlier.
    gone = ("absent", "unidentified")
    still_open = _wait_for_held(base) if latched and (base_dir is not None or _drive_state(base) not in gone) else 0
    drive_now = _drive_state(base) if base_dir is None else "unwatched"
    drive_absent = drive_now in gone
    if not latched and not drive_absent:
        base.mkdir(parents=True, exist_ok=True)
    where = base
    while not where.is_dir() and where.parent != where:
        where = where.parent
    not_done: str | None = "drive_absent" if drive_absent else None
    dev = erased_device(base) if latched else None
    if latched and not_done is None:
        try:
            here = os.stat(where).st_dev
        except OSError:
            here = None
        if dev is None or here is None:
            not_done = "drive_unread"
        elif here != dev:
            not_done = "other_drive"  # the data folder was a mount point: the folder above is another drive
    if not_done is None and not _is_real_dir(where):
        not_done = "no_folder"  # never through a link: the fill files would land wherever it leads
    total = 0
    scrub_dir: Path | None = None
    left_behind = False
    done = 0
    elsewhere = latched and base_dir is None and _LIBRARY_PLACE is not None and _LIBRARY_PLACE[1] != dev
    if not_done is None:
        with erase_owned() if latched else contextlib.nullcontext():  # the scrub's own private files, on this thread
            _sweep_crash_left_scrubs(where)
            try:
                scrub_dir = Path(tempfile.mkdtemp(prefix=_SCRUB_PREFIX, dir=where))
                if latched and os.stat(scrub_dir).st_dev != dev:  # the drive went away since the look above
                    os.rmdir(scrub_dir)
                    scrub_dir, not_done = None, "other_drive"
            except OSError:
                not_done = "no_folder"
            if scrub_dir is not None:
                try:
                    for i in range(passes):
                        fill = scrub_dir / f"scrub_{i}.bin"
                        wrote = _fill_free_space(fill, _cap_bytes)  # nothing once the drive is gone: the folder went with it
                        total += wrote
                        done += wrote > 0
                        with contextlib.suppress(OSError):
                            fill.unlink()
                        _sync_disks()  # the next pass gets the blocks this one gave back, and those another program freed
                finally:  # every way out, an interrupt included
                    shutil.rmtree(scrub_dir, ignore_errors=True)
                    left_behind = os.path.lexists(scrub_dir)
            if not_done is None and total == 0:
                not_done = "nothing_written"  # a full drive, a free space that could not be read, a fill file that could not be made

    _LOG.warning("SECURE-ERASE scrub on %s (%d passes, %d bytes total)", _masked([str(base)], base)[0], done, total)
    return {
        "phase": "free-space-scrub",
        "data_dir": str(base),
        "passes": done or passes,  # those that wrote; the number asked for when nothing was written (scrub_not_done says so)
        "bytes_written": total,
        # R802: "data-folder", "above-data-folder" (the erased folder is not made again for the scrub) or "none".
        "scrub_location": "none" if scrub_dir is None else ("data-folder" if where == base else "above-data-folder"),
        # R805 (c)4: the folder the private scrub folder was made in, shown as a plain path (it may be outside the data folder).
        "scrub_folder": None if scrub_dir is None else str(where),
        # R805 (c)1: why the free space was not overwritten (one of SCRUB_NOT_DONE), never a scrubbed claim then.
        "scrub_not_done": not_done,
        # Row 1627: erased files the app still held open when it wrote, so their blocks were not free and not overwritten.
        "files_still_open": still_open,
        # Row 1627: the library file was on another drive than the data folder: this overwrite wrote only on the data folder's.
        "library_elsewhere": elsewhere,
        # The private folder when it could not be removed (shown as a plain path, to remove by hand); None when it was.
        "scrub_folder_left": str(scrub_dir) if (scrub_dir is not None and left_behind) else None,
        "reserve_bytes": _DISK_RESERVE,
        # Never the clean guarantee when nothing was overwritten (a drive that went away during the erase lands here as
        # "other_drive" or "drive_absent"; its own result already says what happened to it): the plain limit of an overwrite only.
        # R815 (3): the crypto-erase guarantee only when the erase before it found the main database encrypted.
        "limit": "" if elsewhere and not not_done else _DEFENCE_TAIL.strip() if not_done or (_LAST_ERASE_SEPARATE and _LAST_ERASE_ENCRYPTED is True)
        else _SCRUB_NOTE if _LAST_ERASE_ENCRYPTED is True else _clean_note(_LAST_ERASE_ENCRYPTED),
    }
