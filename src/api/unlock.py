"""
The passphrase gate: unlock / first-launch create flows for the encrypted store.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Maintainer-ruled UX (2026-06-11): app start asks for THE passphrase — one
stable secret, "like a user ID" — and unlocks storage. First launch shows a
plain note: choose something unique and remember it; **there is no recovery
and no decryption alternative** (recorded rationale: the corpus is
reconstitutable from the web — a premise that EXPIRES when newsletters ship;
revisit before that lands). ``OO_DB_PASSPHRASE`` serves scripted/headless
runs; ``OO_DB_PLAINTEXT=1`` is the explicit opt-out — there is never a lock
screen over a plaintext file (fabricated security is forbidden).

Honesty: wrong passphrases fail loudly with unlimited local retries (lockout
theater would protect nothing on the operator's own machine); the threat
model is stated where shown — an encrypted file protects a seized/off
machine or a copied file, never a compromised running session.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from src.api import control_lane
from src.api.action_token import require_this_page
from src.monitoring import storage_events
from src.monitoring.secret_scrub import (
    UNENCODABLE_PASSPHRASE,
    UNREADABLE_TEXT,
    http_detail,
    log_failure,
    passphrase_bytes,
    same_passphrase,
    scrub_and_reraise,
)

# Re-exported so the first-launch page and the module that creates the folder cannot
# disagree about the subfolder's name (the maintainer named it; see data_location.py).
from src.safety.data_location import DATA_SUBDIR

_LOG = logging.getLogger("api.unlock")

router = APIRouter(prefix="/api/system", tags=["unlock"])

_MIN_PASSPHRASE = 8

#: Held for the whole passphrase check and the open that follows it (see ``unlock``).
_UNLOCK_ONE_AT_A_TIME = threading.Lock()
#: How many passphrases this process refused through ``_unlock_locked``. A refused key's connection checkpoints the ``-wal`` into the file
#: and deletes it, so the page reading an unlock takes afterwards describes the file after that and not the one the last session left;
#: the reading carries this number so a difference of 0 after a typo is not read as a healthy previous end. Written and read under
#: ``_UNLOCK_ONE_AT_A_TIME`` only.
_REFUSED_ATTEMPTS = 0


def main_db_path(*, without_the_database_module: bool = False) -> Path | None:
    """The live SQLite file, or None on non-SQLite backends (no at-rest layer).

    Row 388, ``without_the_database_module`` (the erase only, src/safety/crypto_erase.py ``_resolve``): when the database module
    cannot be imported because the data folder cannot be used (its marked drive is not there, or an erase latched it:
    ``DataVolumeMissing`` / ``DataFolderErased``), the path is the one it would have named, read the same way (``DATABASE_URL``,
    else the default file in the data folder) WITHOUT making or checking the folder: the panic CLI erases what is off the drive
    with no database module, and its erase leaves out every store on the drive. Every other caller still gets the error."""
    from src.paths import DataFolderErased, DataVolumeMissing, data_dir_path

    try:
        from src.database.session import DATABASE_URL as url
    except (DataVolumeMissing, DataFolderErased):
        if not without_the_database_module:
            raise
        url = os.getenv("DATABASE_URL", f"sqlite:///{data_dir_path() / 'open_omniscience.db'}")
    if not url.startswith("sqlite"):
        return None
    return Path(url.removeprefix("sqlite:///"))


def app_lock_state() -> str:
    """unlocked-plaintext | unlocked-encrypted | locked | fresh (non-SQLite ->
    unlocked-plaintext: the at-rest layer does not apply and doctor says so).

    S3.6: reads the store header through the CACHED accessor, because this runs
    inside the lock middleware -- on every request, including every static asset
    -- and the uncached path is blocking file I/O on the event loop. The
    passphrase half is still read live, so an unlock is visible immediately;
    only the file's own header is cached, and every path that changes it calls
    ``invalidate_header_cache``.
    """
    from src.database.connect import main_header_state, state_for_header
    from src.safety import wipe_marker

    if wipe_marker.asked():  # row 1358: the last wipe was cut; nothing is opened before the page's answer, whatever is left of the store
        return "wipe-unfinished"
    p = main_db_path()
    if p is None:
        return "unlocked-plaintext"
    from src.database import encrypt_at_start

    if encrypt_at_start.running():  # row 1021: closed for the whole run, whatever the swapped header and the held key say
        return "encrypt-at-start"
    state = state_for_header(main_header_state(p))
    # Row 1021 (R1062): this start was asked to encrypt the plaintext library before anything opens it (read once per process).
    if state == "unlocked-plaintext" and encrypt_at_start.asked():
        return "encrypt-at-start"
    return state


#: The states the lock gate answers for; everything else is an open store. "encrypt-at-start" (row 1021) is a PLAINTEXT library the
#: operator asked to encrypt at this start: nothing is opened until the page's answer, and the page says the library is NOT encrypted.
#: "wipe-unfinished" (row 1358) is a start that found a cut emergency wipe: it is asked about before anything else.
LOCKED_STATES = ("locked", "fresh", "encrypt-at-start", "wipe-unfinished")


def app_is_locked() -> bool:
    return app_lock_state() in LOCKED_STATES


#: Paths served while locked: the unlock flow itself + the static assets it
#: needs. Everything else answers 503 {"locked": true} until the store opens.
ALLOWED_WHILE_LOCKED = (
    "/unlock",
    "/api/system/lock-state",
    "/api/system/unlock",
    "/api/system/create-db",
    # What the verify connection is doing while a passphrase is being checked (rank 5, phase 0):
    # numbers only, and ``{"active": false}`` whenever no unlock attempt is running. NB: the
    # ``"/api/system/unlock"`` entry above already matches it (the gate matches by PREFIX), so this
    # line adds no reach; it names the path so that tightening the match to exact paths one day
    # cannot silently lock the unlock page's own progress poll out.
    "/api/system/unlock-progress",
    "/api/health",
    # The data-drive countdown (R86) must reach a LOCKED app too: a drive can be pulled
    # while the unlock screen is up. It answers a phase and a number of seconds, never
    # the folder's path, so a locked app still discloses nothing but that it is locked.
    "/api/system/data-volume",
    # The first-launch legal-consent step runs BEFORE the store exists (between the
    # language and passphrase steps), so its endpoints must answer while fresh/locked:
    # read/accept the documents, download them, or decline (which uninstalls).
    "/api/legal/",
    "/static/",
    "/favicon",
    # NB: "/sw.js" was allowlisted here for a root-scoped service worker that was
    # removed 2026-08-04 (see src/api/main.py) — nothing registered it, and the
    # worker's own fetch guard declines "/" regardless. The worker still registers
    # from the unlock screen at /static/sw.js, which "/static/" above already
    # allows, so its reachability is unchanged.
)

#: Paths served ONLY while the state is ``fresh`` -- no store exists yet -- and still
#: refused (503) while an existing store is locked. The first-launch "Where should your
#: corpus live?" step runs between the legal step and the passphrase, i.e. exactly at
#: ``fresh``; it was unreachable because this gate answered 503 for it (2026-09-26
#: click-through, I15/P4/U1). EXACT paths, never a prefix: the step needs these three
#: calls (GET and POST on the first, POST on the second) and nothing that might later
#: be mounted beside them. Against a LOCKED store the answer stays what it was -- the
#: endpoints would disclose the data folder's path, and a locked app says nothing but
#: that it is locked. The handlers' own ``fresh`` checks remain the second wall.
#: Row 1034 (R1032): the panic wipe and the uninstall answer while locked, matched as EXACT paths (never a prefix: the
#: uninstall's plan preview stays locked, because the locked screen does not need it and opening it would change nothing a
#: wipe needs; the wipes' own answers do name folders, after the wipe has run, to the page that asked). They need the app's own
#: page (an Origin naming this server and the per-start token, src.api.action_token), as the decline does: a locked app can
#: still be wiped without the passphrase, by whoever sits at it, which is the point of a panic wipe.
ALLOWED_EXACT_WHILE_LOCKED = (
    "/api/safety/panic",
    "/api/safety/panic/confirmed",
    "/api/safety/uninstall",
)

ALLOWED_ONLY_WHILE_FRESH = (
    "/api/system/data-location",
    "/api/system/data-location/check",
)


#: Row 1021: the two answers of the page at a start asked to encrypt (exact paths).
ALLOWED_ONLY_AT_START = (
    "/api/system/encrypt-at-start",
    "/api/system/encrypt-at-start/skip",
)


#: Row 1358: the other answer of the page at a start that found a cut wipe (finishing it is the wipe itself, allowed above).
KEEP_WHAT_IS_LEFT = "/api/system/wipe-unfinished/keep"


def allowed_while_locked(path: str, state: str) -> bool:
    """Does the lock gate let ``path`` through in ``state`` (one of ``LOCKED_STATES``)?"""
    if any(path == p or path.startswith(p) for p in ALLOWED_WHILE_LOCKED) or path in ALLOWED_EXACT_WHILE_LOCKED:
        return True
    if state == "encrypt-at-start" and path in ALLOWED_ONLY_AT_START:
        return True
    if state == "wipe-unfinished" and path == KEEP_WHAT_IS_LEFT:
        return True
    return state == "fresh" and path in ALLOWED_ONLY_WHILE_FRESH


class PassphraseBody(BaseModel):
    passphrase: str


class CreateBody(BaseModel):
    passphrase: str
    confirm: str


class DataLocationBody(BaseModel):
    path: str


class EncryptBody(BaseModel):
    passphrase: str
    confirm: str
    consent: bool = False


@router.get("/doctor")
def doctor() -> dict:
    """Attest the REAL at-rest state of every store (header reads, never
    assumptions) + the threat model. The honest answer to 'is my corpus
    encrypted?'."""
    from src.database.connect import get_passphrase, have_driver, is_encrypted_file
    from src.paths import data_dir

    def _store(p: Path | None) -> dict:
        if p is None:
            return {"state": "n/a", "note": "non-SQLite backend"}
        enc = is_encrypted_file(p)
        if enc is None:
            return {"state": "absent"}
        if not enc:
            return {"state": "plaintext"}
        # R821 (1)/(2): a header that is not SQLite's only LOOKS encrypted; "encrypted" once the held key opened it here
        out: dict = {"state": "looks_encrypted", "evidence": "header"}
        if get_passphrase():
            try:
                from src.database.connect import connect

                c = connect(p, check_same_thread=False)
                try:
                    ver = c.execute("PRAGMA cipher_version").fetchone()
                    c.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    if ver and ver[0]:  # a plaintext file swapped in since the header read opens without a cipher: never "encrypted"
                        out = {"state": "encrypted", "evidence": "key", "cipher": ver[0]}
                finally:
                    c.close()
            except Exception:  # noqa: BLE001 - attestation must not raise
                pass
        return out

    keys_dir = data_dir() / "keys"
    key_files = sorted(p.name for p in keys_dir.iterdir()) if keys_dir.is_dir() else []
    # THE LANES ARE STORES, so this endpoint reports them. It answers the operator's
    # question "is my data encrypted?", and an answer that enumerates two files while a
    # third sits in the clear beside them is not a narrower answer — it is a wrong one,
    # and it is wrong in the direction the no-fabricated-security rule exists to forbid.
    # Read from the registry, with each lane's state taken from its own file HEADER by
    # the same ``_store`` every other row uses; an absent lane reports "absent", which
    # is the honest state for a lane the operator has never opened.
    from src.database import at_rest_state
    from src.versioned.lanes import all_lanes

    # R742: the per-lane lines read the SAME files the at-rest status (and ``encrypt_all``) reads, so the panel can never show
    # "encrypted" above a lane line that says otherwise. Without a SQLite corpus there is no list: the registry's
    # names under the data folder, as before.
    rows = dict(at_rest_state.stores())
    at_rest = at_rest_state.status()
    # Row 149: the custody and lane lines ARE the status's rows (a store under another passphrase reads as that, an unreadable one
    # says why), so no line can say less than the status above it, and no store is opened a second time here.
    by_store = {r["store"]: r for r in at_rest["stores"]}

    def _line(name: str, fallback: Path) -> dict:
        row = by_store.get(name)
        if row is None:
            return _store(rows.get(name, fallback))
        return {k: v for k, v in row.items() if k in ("state", "reason", "key_checked", "cipher", "evidence")}

    def _corpus_line() -> dict:
        main = main_db_path()
        if main is None or "corpus" not in by_store:
            return _store(main)
        line = _line("corpus", main)
        if line["state"] in ("encrypted", "looks_encrypted"):
            # the cipher, read as before; an unreadable library says why instead of "absent". R821: when the held key opens it here,
            # that keyed reading is the evidence the line carries (a record, or a header, is not).
            keyed = _store(main)
            if keyed.get("evidence") == "key":
                line.update(keyed)
        return line

    lanes = {spec.kind: _line(f"lane:{spec.kind}", data_dir() / spec.filename) for spec in all_lanes()}
    from src.safety.crypto_erase import plaintext_body_rewrite_supported

    return {
        # Row 392 (Plan on R818 (a)): whether an erase here rewrites a plaintext main database's body after deleting it (POSIX);
        # the page says its "may take several minutes" notice only then.
        "erase_rewrites_plaintext_body": plaintext_body_rewrite_supported(),
        "driver": have_driver(),
        # R742: the whole set at once. ``complete`` is never true while any store is plaintext, and the plaintext pre-encrypt
        # snapshots still on the disk are named, so "encrypted" is never read as "no plaintext anywhere".
        "at_rest": {
            "complete": at_rest["complete"],
            "pending": at_rest["pending"],
            "not_this_key": at_rest["not_this_key"],
            "unchecked": at_rest["unchecked"],
            "busy": at_rest["busy"],
            "key_held": at_rest["key_held"],
            "looks_encrypted": at_rest["looks_encrypted"],  # R821: header only, never counted as encrypted
            "plaintext_snapshots": at_rest["plaintext_snapshots"],
            "export_leftovers": at_rest.get("export_leftovers", []),  # row 1048: names only
            "other_names": at_rest.get("other_names", []),  # row 1505: unencrypted stores with a second name (a hard link)
        },
        "corpus": _corpus_line(),
        "custody_log": _line("custody", data_dir() / "custody_log.db"),
        "anchor_book": _line("anchors", data_dir() / "anchors.db"),
        "lanes": lanes,
        "signing_keys": {
            "files": key_files,
            "note": "wrapped with scrypt+AES-GCM when a passphrase is held (a key written before is "
            "wrapped in place, the same key, by the encryption, at the next unlock, or the first time it loads under one); "
            "plaintext 0600 otherwise",
        },
        "threat_model": "At-rest encryption protects a seized or copied file. "
        "It cannot protect a compromised running session (keys live in memory), "
        "and it is independent of full-disk encryption only if the passphrases differ.",
    }


#: How long the encryption waits for work already in flight on the corpus (a drain, a re-index batch: ``corpus_lease``) before it
#: refuses, naming it. The restore's figure for the same wait (``repair.QUIESCE_S``, the lease module's own default); the
#: alternative to waiting is a file swap under a connection that would go on writing to the replaced file.
ENCRYPT_QUIESCE_S = 180.0


@contextmanager
def _alone_with_the_library() -> Iterator[None]:
    """Hold the machine for the whole of an encryption in place: ``owns_the_machine()`` is true from before the pool is disposed
    until after the keyed pool is back, and work already in flight that takes a lease has ended (or the encryption is refused, by name).
    A connection a request holds from before the swap takes no lease: the swap is made inside the library's window
    (``encrypt_database(..., library=True)``), which refuses such a connection from its first line, so a save queued on the gate fails
    loudly ("do it again") instead of landing in the replaced file.

    Encrypting swaps the corpus file (``os.replace``) under the write gate, and the gate does not reach the storage guard's drain
    (its checkpoint opens a connection to the live path, and since the passive step needs no gate it can start while a writer
    holds it). A drain that opened a connection to the plaintext path between the swap and the keyed dispose would leave a log of
    the old file beside the new one. So: the exclusive window (``drain_if_due`` declines while it is open, the collection loop
    stands aside, as for a restore), then a wait for the leases of work already in flight, refused by name when it does not end.
    The window is opened BEFORE the wait: the drain asks again once it holds its lease, so one of the two always sees the other.

    This is a request handler, so the window's resume does not retry on this thread (``resume_retries=0``): a collection pass that is
    still winding down when the encryption ends (``stop()`` joins for 10 s only) would otherwise keep the response, and the drain's
    refusal, for up to 19 x 30 s after the store was already encrypted. The pending-resume watcher takes it over, as it does for any
    resume that finds the old pass alive."""
    from src.database.corpus_lease import foreign_note, wait_for_quiescence
    from src.scheduler.runner import exclusive_window

    with exclusive_window(resume_retries=0):
        held = wait_for_quiescence(ENCRYPT_QUIESCE_S)
        if held:
            raise HTTPException(
                status_code=409,
                detail="another job is still writing to the library ("
                + ", ".join(held)
                + f") after waiting {ENCRYPT_QUIESCE_S:.0f} s; nothing was encrypted" + foreign_note(held),
            )
        yield


#: R742: the retry finishes the stores left plaintext only under the passphrase the library is already open with.
FINISH_NEEDS_THE_SAME_PASSPHRASE = "type the passphrase the library is already encrypted with to finish the other stores"
#: Row 153: the retry's answers when nothing is pending, each true at the state it names (fixed words, keyed in every locale; the
#: Settings panel names the stores, which these words cannot carry and still be translated).
NOTHING_LEFT = "there is nothing left for this button to encrypt"  # row 1390: never "every store"
NOTHING_LEFT_BUT_UNCHECKED = (
    "A store could not be checked right now (in use, being encrypted, or a read error), so it may still be unencrypted. Try again "
    "in a moment; Settings names it."
)
NOTHING_LEFT_BUT_NOT_THIS_KEY = (
    "Every store this passphrase opens is already encrypted. Some stores do not open with it (another passphrase, or a damaged "
    "file) and are left as they are; Settings names them."
)


def _nothing_left_words(st: dict) -> str:
    """The 409 of a retry with nothing pending: a store not checked to its end first (busy, a read error after its header, a swap in
    progress: a moment later may differ, and a store whose header could not be read may be plaintext), then a store under another
    passphrase, else nothing is left. Never "nothing left" while one of the first two holds."""
    if st.get("busy") or (st.get("key_held") and st.get("unchecked")) or st.get("looks_encrypted"):
        # R821: a store that only LOOKS encrypted (the library among them) is not checked either, never "already encrypted"
        return NOTHING_LEFT_BUT_UNCHECKED
    if st.get("not_this_key"):
        return NOTHING_LEFT_BUT_NOT_THIS_KEY
    return NOTHING_LEFT


@router.post("/encrypt-db")
def encrypt_db(body: EncryptBody) -> dict:
    """One-way encryption of an EXISTING plaintext store (snapshot first,
    explicit consent, never silent). Covers corpus + custody log (D6)."""
    from src.database import at_rest_state
    from src.database.connect import SnapshotLeftOnDisk, get_passphrase, set_passphrase

    # R742's fixed 409 words come in here, never at module level: importing the app must not import the store.
    from src.database.encrypt_tool import (
        EncryptNoRoom,
        EncryptPartial,
        EncryptToolError,
        encrypt_all,
    )
    from src.database.session import dispose_engine

    state = app_lock_state()
    if state == "unlocked-encrypted":
        # R742: a run whose library was encrypted and whose other stores were not is FINISHED here, never refused with "only a
        # plaintext store": the retry resumes. Only with the passphrase the library is open with, so no store is ever encrypted
        # under a second key; the comparison cannot raise and answers for every text.
        held_key = get_passphrase()
        if held_key is not None:
            at_rest_state.prove_corpus(held_key)  # R821: the library proven with the key it is open with, before it counts
        st = at_rest_state.status()
        if not st["pending"]:
            raise HTTPException(status_code=409, detail=_nothing_left_words(st))
        held = get_passphrase()
        if held is None or not same_passphrase(body.passphrase, held):
            raise HTTPException(status_code=403, detail=FINISH_NEEDS_THE_SAME_PASSPHRASE)
    elif state != "unlocked-plaintext":
        raise HTTPException(
            status_code=409, detail="only an unlocked plaintext store can be encrypted"
        )
    if not body.consent:
        raise HTTPException(
            status_code=400,
            detail="explicit consent required: there is no recovery and no "
            "decryption alternative if the passphrase is lost",
        )
    if body.passphrase != body.confirm:
        raise HTTPException(status_code=400, detail="passphrases do not match")
    from src.database.rebuild import REBUILD_JOB

    if REBUILD_JOB.status().get("state") == "running":
        raise HTTPException(
            status_code=409, detail="the library is being rebuilt at the current storage settings; encrypt it once the rebuild has finished"
        )
    # The key typed into this request is not held until the store is encrypted, so the nets that read what the process holds
    # cannot know it, and an engine's error can quote the statement that carried it: what escapes the block is converted.
    with scrub_and_reraise(_LOG, "encrypt in place failed", body.passphrase), _alone_with_the_library():
        dispose_engine()
        try:
            # R742: the key is held from the moment the library is ciphertext, so a later store's failure leaves the app open on
            # the library it can read, never keyless against an encrypted file.
            reports = encrypt_all(body.passphrase, on_library_encrypted=lambda: set_passphrase(body.passphrase))
        except EncryptPartial as partial:
            dispose_engine()  # next connection opens through the keyed factory
            _close_plaintext_serves()
            _LOG.warning("store encryption partly done: the library is encrypted, other stores are still pending")
            # R793: a store refused for room is said after the partial words (``str(partial)``), in its own fixed sentence (no path,
            # no key), through the one scrub every detail carrying an exception takes.
            raise HTTPException(status_code=409, detail=http_detail(partial, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
        except EncryptNoRoom as refused:
            # R793: the library refused for room before any file was made, so every store is as it was. Fixed words that name the
            # needed and the free space (or which was not read), never a path or a key: 507, as the other space refusals.
            raise HTTPException(status_code=507, detail=http_detail(refused, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
        except SnapshotLeftOnDisk as left:
            # R794: the library's plaintext copy failed and its unfinished file could not be removed, before the library was touched.
            # Its fixed words name that path (no key, no driver text: it is raised with neither), so the operator can delete it.
            raise HTTPException(status_code=500, detail=http_detail(left, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
        except EncryptToolError as exc:
            raise HTTPException(status_code=400, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)) from None
        set_passphrase(body.passphrase)
        dispose_engine()  # next connection opens through the keyed factory
        _close_plaintext_serves()  # a serve built while plaintext may hold a plaintext offload folder: retire it with its folder
    at_rest = at_rest_state.status()
    _LOG.info("store encrypted in place")
    # "encrypted" says every store is: never true while one is plaintext (R742).
    return {"encrypted": at_rest["complete"], "reports": reports, "state": app_lock_state(), "at_rest": at_rest}


# --- Row 1021 (R1062): "Encrypt at next start" -------------------------------------------------------------------------------


class AtNextStartBody(BaseModel):
    consent: bool = False
    cancel: bool = False


class AtStartBody(BaseModel):
    passphrase: str
    confirm: str
    consent: bool = False


#: Why "Encrypt at next start" is not offered (fixed words; the page says each in the operator's language).
AT_START_NOT_OFFERED = {
    "not-plaintext": "the library is not an unencrypted store open in this session",
    "parts": "the library has parts, which are encrypted only from Settings",
    "fits-now": "there is room to encrypt now",
    "no-room": "there is not enough free space for two copies either",
    "not-read": "the free space or a store's size could not be read",
}


def _at_start_offer() -> dict:
    """Whether "Encrypt at next start" is offered now, and the two figures for the first store that does not fit now: the room
    for three copies (now) and for two (at the next start), beside the free space. Sizes by stat only, nothing opened."""
    from src.backup.folder_backup import human_bytes
    from src.database import at_rest_state, encrypt_at_start
    from src.database.connect import is_encrypted_file
    from src.database.encrypt_tool import _disk_free, _library_has_parts, _store_label
    from src.database.file_identity import places

    out: dict = {"offered": False, "requested": encrypt_at_start.requested_on_disk()}
    main = main_db_path()
    if main is None or app_lock_state() != "unlocked-plaintext":
        # a request is said only beside a plaintext library: one left beside an encrypted library is stale (removed at boot)
        return {**out, "requested": False, "why": "not-plaintext"}
    if _library_has_parts(main):
        return {**out, "why": "parts"}
    short = None
    for name, path in at_rest_state.stores(main):
        p = places(Path(path))[-1]  # row 1505: the copies are made beside the real file
        try:
            if not p.is_file() or p.stat().st_size == 0 or is_encrypted_file(p) is not False:
                continue
            size = p.stat().st_size
            with contextlib.suppress(FileNotFoundError):  # no log file: nothing beyond the file itself is copied
                size += os.stat(str(p) + "-wal").st_size
            free = _disk_free(p.parent)
        except OSError:
            return {**out, "why": "not-read"}
        if free < 2 * size:
            return {**out, "why": "no-room", "store": _store_label(name), "needed_at_start": human_bytes(2 * size),
                    "free": human_bytes(free)}
        if free < 3 * size and short is None:
            short = (name, size, free)
    if short is None:
        return {**out, "why": "fits-now"}
    name, size, free = short
    return {**out, "offered": True, "store": _store_label(name), "needed_now": human_bytes(3 * size),
            "needed_at_start": human_bytes(2 * size), "free": human_bytes(free)}


@router.get("/encrypt-at-next-start")
def encrypt_at_next_start_offer() -> dict:
    """Row 1021: whether the encryption can be asked for the next start, with both room figures, and whether it already is."""
    return _at_start_offer()


@router.post("/encrypt-at-next-start")
def encrypt_at_next_start(body: AtNextStartBody) -> dict:
    """Row 1021 (R1062): ask the next start to encrypt the plaintext library (or ``cancel`` that). Writes a marker that holds no
    secret and nothing about the operator; the passphrase is typed at that start and never stored. Refused unless offered now."""
    from src.database import encrypt_at_start

    if body.cancel:
        if not encrypt_at_start.withdraw():
            raise HTTPException(status_code=500, detail="the request for the next start could not be removed")
        return {"requested": False}
    if not body.consent:
        raise HTTPException(
            status_code=400,
            detail="explicit consent required: there is no recovery and no decryption alternative if the passphrase is lost",
        )
    offer = _at_start_offer()
    if not offer.get("offered"):
        raise HTTPException(status_code=409, detail=AT_START_NOT_OFFERED.get(str(offer.get("why")), "not offered"))
    try:
        encrypt_at_start.request()
    except OSError:
        raise HTTPException(status_code=500, detail="the request for the next start could not be written") from None
    _LOG.info("encryption asked for the next start")
    return {**_at_start_offer(), "requested": True}


#: Row 1021: the library was encrypted at this start but the app could not open it; the key is dropped, so the next look is the
#: lock screen. Fixed words (never the error's own), translated by the page.
AT_START_ENCRYPTED_NOT_OPENED = (
    "The library is now encrypted with this passphrase, but the app could not open it. Unlock it with this passphrase; if that "
    "fails again, restart the app."
)
#: Row 1021: "Start without encrypting" removed the request but the app could not open the (still unencrypted) library.
AT_START_NOT_OPENED = "The app could not open the library. Restart the app."


def _close_until_restart(encrypted: bool, words: str) -> None:
    """After a failed open at a start asked to encrypt: the app goes offline and the start-up status says ``words`` (so a reload
    or a second tab is told what the answering page was told). Where no key was held (the library is plaintext, so no lock screen
    follows) the opening gate stays closed and says the open failed, as after a failed open at boot."""
    from src.api.startup_status import set_startup

    try:
        from src.ingest import activate_kill_switch

        activate_kill_switch()
    except Exception as exc:  # noqa: BLE001 - the gate below is what keeps the app closed
        log_failure(_LOG, "could not engage airplane mode after a failed open at start", exc, level=logging.WARNING)
    set_startup("error", "opening the database", error=words, queryable=False)
    from src.api import main as app_main

    if encrypted:
        # the key is dropped: the lock gate is closed, and an unlock opens the app the usual way (and says its own status)
        app_main._boot_open_state = None
        return
    app_main._boot_open_state = "failed"


def _open_after_the_answer(*, encrypted: bool, said_first: str = "") -> None:
    """After the page's answer at a start asked to encrypt: the store opens and the start-up upkeep runs as after an unlock. A
    failure to open is handled as the unlock handles it: the key (if any) and the engine are dropped, so the app never reads as open
    when it is not, and the page is told what is true now in fixed words (the migration sentence, or that it could not open),
    after ``said_first`` when it is given (a refusal's own fixed words, said before the open's)."""
    from src.api import main as app_main
    from src.database.connect import set_passphrase
    from src.database.country_form import MigrationUnfinished

    # The opening gate (row 1076) answers every request until the store is open AND airplane mode is engaged (_finish_unlock
    # engages it before it returns): the lock gate is already open here (the request is cleared, or the key is held).
    app_main._boot_open_state = "opening"
    waits_for_migration = False
    try:
        try:
            _finish_unlock()
        except MigrationUnfinished:
            waits_for_migration = True  # not bound: the answer below is a fixed sentence, never the error's own words
            raise
    except Exception as exc:
        log_failure(_LOG, "the library did not open after the answer at start", exc)
        if encrypted:
            set_passphrase(None)
            _close_serves_of_the_cleared_key()
        try:
            from src.database.session import dispose_engine

            dispose_engine()
        except Exception as dispose_exc:  # noqa: BLE001 - a later unlock disposes the engine again before it connects
            log_failure(_LOG, "engine dispose after a failed open at start failed", dispose_exc, level=logging.DEBUG)
        words = (
            "a country-form migration of this store started and did not finish, so it cannot be opened yet. Close "
            "everything that has the store open and run `open-omniscience migrate-countries` in a terminal: it "
            "resumes where it stopped, and it names the verified safety copy taken before the run began."
        ) if waits_for_migration else (AT_START_ENCRYPTED_NOT_OPENED if encrypted else AT_START_NOT_OPENED)
        _close_until_restart(encrypted, words)
        raise HTTPException(
            status_code=409 if waits_for_migration else 500, detail=f"{said_first} {words}" if said_first else words
        ) from None
    app_main._boot_open_state = "open"


@router.post("/encrypt-at-start/skip", dependencies=[Depends(require_this_page)])
def encrypt_at_start_skip() -> dict:
    """Row 1021: "Start without encrypting": the request is removed and the app starts as usual, unencrypted."""
    from src.database import encrypt_at_start

    with _AT_START_ONE_AT_A_TIME:  # never beside a running encryption, and never twice
        if app_lock_state() != "encrypt-at-start" or encrypt_at_start.running():
            raise HTTPException(status_code=409, detail="this start was not asked to encrypt")
        from src.api import main as app_main

        # Opus read A of #2744: the opening gate closes BEFORE the request goes, so no request of another tab reaches a data route
        # in between (the lock gate opens the moment the request is gone)
        app_main._boot_open_state = "opening"
        gone = encrypt_at_start.clear()
        _LOG.info("encryption at this start declined; the app starts unencrypted")
        _open_after_the_answer(encrypted=False)
    return {"started": True, "request_removed": gone, "state": app_lock_state()}


@router.post("/wipe-unfinished/keep", dependencies=[Depends(require_this_page)])
def keep_what_the_wipe_left() -> dict:
    """Row 1358: "Keep what is left": the file that says a wipe was cut is removed and this start goes on as any other: the unlock page, the first launch, or the
    library opened when it needs no passphrase. Nothing is erased and nothing is said to be."""
    from src.api import main as app_main
    from src.safety import wipe_marker

    with _AT_START_ONE_AT_A_TIME:
        if app_lock_state() != "wipe-unfinished" or (phase := _wipe_phase()[0]) in ("ended", "gone"):
            raise HTTPException(status_code=409, detail="No unfinished wipe is waiting for an answer.")
        if phase == "running":  # its file is what makes the next start ask, should it be cut
            raise HTTPException(status_code=409, detail=wipe_marker.STILL_RUNNING)
        before = app_main._boot_open_state
        app_main._boot_open_state = "opening"  # as in the skip above: no request of another tab reaches a data route in between
        if not wipe_marker.keep_what_is_left():
            app_main._boot_open_state = before
            raise HTTPException(status_code=500, detail="The file that says a wipe did not finish could not be removed, so the next start asks again.")
        _LOG.warning("an unfinished emergency wipe was left as it is: the app starts with what remains")
        state = app_lock_state()
        if state in LOCKED_STATES:
            app_main._boot_open_state = before
        else:
            _open_after_the_answer(encrypted=state == "unlocked-encrypted")
    return {"state": app_lock_state()}


@router.post("/encrypt-at-start", dependencies=[Depends(require_this_page)])
def encrypt_at_start_now(body: AtStartBody) -> dict:
    """Row 1021 (R1062): encrypt the plaintext library at this start, before anything opened it, reading each store directly while
    it is proven that nothing else in the app has it open (two copies). The passphrase is in this request only. A refusal before the
    library is encrypted changes nothing and the page asks again (or starts without encrypting); after it, the app opens with the key
    and the stores left are finished at the next unlock, as after the encrypt button."""
    from src.api import main as app_main
    from src.database import at_rest_state, encrypt_at_start
    from src.database.connect import (
        SnapshotLeftOnDisk,
        get_passphrase,
        invalidate_header_cache,
        is_encrypted_file,
        key_generation,
        set_passphrase,
    )
    from src.database.encrypt_tool import (
        AT_START_REQUEST_LEFT,
        AT_START_REQUEST_REMOVED,
        AT_START_WORDS_OF,
        AtStartRefused,
        EncryptNoRoom,
        EncryptPartial,
        EncryptToolError,
        encrypt_all,
    )

    if app_lock_state() != "encrypt-at-start":
        raise HTTPException(status_code=409, detail="this start was not asked to encrypt")
    if not body.consent:
        raise HTTPException(
            status_code=400,
            detail="explicit consent required: there is no recovery and no decryption alternative if the passphrase is lost",
        )
    if body.passphrase != body.confirm:
        raise HTTPException(status_code=400, detail="passphrases do not match")
    with scrub_and_reraise(_LOG, "encrypt at start failed", body.passphrase), _AT_START_ONE_AT_A_TIME:
        if app_lock_state() != "encrypt-at-start":  # a second answer that waited behind the first
            raise HTTPException(status_code=409, detail="this start was not asked to encrypt")
        partial: str | None = None
        refused_at_start: str | None = None  # R1062 as amended 2026-12-19: the library's quiet point was not reached
        # Whether the library was swapped to ciphertext and its key handed over: the hand-over moves the key generation (never a
        # held key read as such: OO_DB_PASSPHRASE can hold one beside a plaintext library), or the header reads as ciphertext.
        # Read ONCE, when the run ends, and that one answer is used below.
        gen_before = key_generation()
        swapped = False
        try:
            with encrypt_at_start.run_window():
                try:
                    reports = encrypt_all(
                        body.passphrase,
                        on_library_encrypted=lambda: set_passphrase(body.passphrase),
                        at_start=True,
                    )
                except EncryptPartial as left:
                    # the run's words, read once and with the passphrase out of them (the page shows them before the app opens)
                    partial = http_detail(left, "", body.passphrase, withheld=UNREADABLE_TEXT)
                    reports = {}
                except EncryptNoRoom as refused:
                    raise HTTPException(
                        status_code=507, detail=http_detail(refused, "", body.passphrase, withheld=UNREADABLE_TEXT)
                    ) from None
                except AtStartRefused as not_quiet:
                    # fixed words (no path, no passphrase); the request is removed and the library opens unencrypted below. Read
                    # from the refusal's CLASS (each reason is its own class; a driver's error sits in their chain, so
                    # http_detail would give the class name only); anything else goes through http_detail
                    refused_at_start = AT_START_WORDS_OF.get(type(not_quiet)) or http_detail(
                        not_quiet, "", body.passphrase, withheld=UNREADABLE_TEXT
                    )
                    reports = {}
                except SnapshotLeftOnDisk as left_copy:
                    raise HTTPException(
                        status_code=500, detail=http_detail(left_copy, "", body.passphrase, withheld=UNREADABLE_TEXT)
                    ) from None
                except EncryptToolError as exc:
                    raise HTTPException(
                        status_code=400, detail=http_detail(exc, "", body.passphrase, withheld=UNREADABLE_TEXT)
                    ) from None
                finally:
                    # Inside the run window, so the gate stays closed until this is done. Whatever ended the run: once the
                    # library was handed over it is ciphertext, so the request is done; before that nothing changed, and the page
                    # asks again.
                    # the hand-over sets a key; a clear (the panic wipe) also moves the generation but holds none
                    swapped = key_generation() != gen_before and get_passphrase() is not None
                    with contextlib.suppress(Exception):  # the header only adds evidence; a failed read never undoes the above
                        main = main_db_path()
                        swapped = swapped or (main is not None and is_encrypted_file(main) is True)
                    if swapped:
                        app_main._boot_open_state = "opening"  # Opus read A of #2744: the opening gate closes before the request goes
                        _close_plaintext_serves()  # none is built before this answer; closed all the same, as after the encrypt button
                        invalidate_header_cache()  # the lock state reads the swapped file's header now, not the cached plaintext one
                        encrypt_at_start.clear()
                        _LOG.info("store encrypted at start" + (" (other stores still pending)" if partial is not None else ""))
        except BaseException as stopped:
            if swapped:
                log_failure(_LOG, "the encryption at start stopped after the library was encrypted", stopped, body.passphrase)
                _open_after_the_answer(encrypted=True)  # the library is ciphertext under the key held: open it, then say the error
            raise
        if swapped:
            _open_after_the_answer(encrypted=True)
        elif refused_at_start is not None:
            # R1062 as amended 2026-12-19 (condition 3): the library stays plaintext as recovered, the request is removed (never
            # retried silently at a later start), the app opens unencrypted, and the page is told why in the fixed words.
            # The library opens unencrypted whether or not the request could be removed, as "Start without encrypting" does (reads
            # of #2744 round 2: a request left on disk no longer keeps this start waiting once it was asked, so nothing must be
            # served before the open). The words say which happened to the request, and the open's own failure after them.
            app_main._boot_open_state = "opening"
            gone = encrypt_at_start.clear()
            _LOG.info("the library was not encrypted at this start (its quiet point was not reached); it opens unencrypted"
                      + ("" if gone else "; the request could not be removed"))
            words = f"{refused_at_start} {AT_START_REQUEST_REMOVED if gone else AT_START_REQUEST_LEFT}"
            _open_after_the_answer(encrypted=False, said_first=words)  # a failed open says these words first, then its own
            raise HTTPException(status_code=409, detail=words)
    at_rest = at_rest_state.status()
    out = {"encrypted": at_rest["complete"], "reports": reports, "state": app_lock_state(), "at_rest": at_rest}
    if partial is not None:
        out["partial"] = partial
    return out


_AT_START_ONE_AT_A_TIME = threading.Lock()


@router.get("/data-location")
def data_location() -> dict:
    """Where the corpus will live, and whether that is still a choice.

    ``offerable`` is the whole point: a data location may only be chosen while the state is
    ``fresh``. ``src.paths.data_dir()`` re-reads the environment on every call while
    ``DATABASE_URL``/``engine``/``SessionLocal`` are frozen at module import, so a switch
    made after a store exists would move the keys, the custody log and the model store to
    the new folder and leave the corpus behind in the old one -- and the next start would
    follow the environment to the new, empty folder and report ``fresh``, with the
    operator's corpus orphaned. Moving an existing corpus is the plain-folder-copy path the
    manual documents (app stopped, copy the folder), deliberately not a button here.
    """
    from src.paths import data_dir

    state = app_lock_state()
    explicit = _explicit_data_dir()
    if state != "fresh":
        why = (
            "A corpus already exists here. Moving it is a file copy with the app stopped, "
            "not a setting — see the manual."
        )
    elif explicit:
        why = _EXPLICIT_WHY
    else:
        why = None
    return {
        "data_dir": str(data_dir()),
        "explicit_override": explicit,
        "state": state,
        "offerable": why is None,
        "subdir": DATA_SUBDIR,
        "why_not_offerable": why,
    }


# An operator who set OO_DATA_DIR has already chosen, and `src.paths.data_dir()` lets that
# variable win over everything. A folder this step recorded in oo.env would then either
# silently replace the operator's own choice at the next `scripts/launch.sh` start (which
# sources the file after the environment) or be ignored by any start that does not read the
# file. Neither is the control as shown, so it is not offered and both write paths refuse;
# unlock.js already skips the step on `offerable` (open-on-main row 14).
_EXPLICIT_WHY = (
    "OO_DATA_DIR is set for this launch, so the corpus lives in the folder it names. "
    "To use another folder, change OO_DATA_DIR before starting the app."
)


def _explicit_data_dir() -> bool:
    """True when the operator named the data folder themselves (``OO_DATA_DIR``)."""
    return bool(os.getenv("OO_DATA_DIR"))


def _refuse_unless_offerable() -> None:
    if app_lock_state() != "fresh":
        raise HTTPException(status_code=409, detail="a database already exists")
    if _explicit_data_dir():
        raise HTTPException(status_code=409, detail=_EXPLICIT_WHY)


@router.post("/data-location/check")
def data_location_check(body: DataLocationBody) -> dict:
    """Could the corpus live in this folder? Read-mostly; changes no setting.

    Gated on ``fresh`` like the write below: after a store exists the answer is not
    actionable, and an ungated probe would let anything reaching loopback create
    directories by asking questions.
    """
    from src.safety.data_location import preflight

    _refuse_unless_offerable()
    return preflight(body.path)


@router.post("/data-location")
def data_location_set(body: DataLocationBody) -> dict:
    """Record the folder in ``oo.env`` so the NEXT launch uses it.

    Refuses once a store exists (see :func:`data_location` for why that is a data-safety
    refusal rather than a convenience one). Nothing is copied and nothing is opened: at
    ``fresh`` there is no corpus yet, which is exactly why this is the only safe moment.
    """
    from src.safety.data_location import persist

    _refuse_unless_offerable()
    out = persist(body.path)
    if not out.get("saved"):
        raise HTTPException(status_code=400, detail=out.get("reason", "could not save"))
    _LOG.info("data location recorded")
    return out


@router.get("/data-volume")
def data_volume_state() -> dict:
    """The data-drive watchdog's phase (R86): ``ok`` · ``reconnect`` · ``shutdown`` ·
    ``restarting`` · ``closing``, with the seconds left in a countdown. Needs no database."""
    from src.paths import LAUNCH, data_dir
    from src.safety.data_volume import MONITOR

    # R711: whether the data folder is shared with other files, for the notice both pages show at start (data-volume.js). Read
    # once per folder and process: it is a fact about where the operator put the data, and this endpoint is polled.
    # ``other_data_folder``: another folder is recorded and was not opened. Its name, like every path, is not said here: /data-folders.
    return {**MONITOR.snapshot(), "data_folder_scope": _data_folder_scope(str(data_dir())), "other_data_folder": LAUNCH.state == "two-libraries"}


@router.get("/data-folders")
def data_folders() -> dict:
    """The folder whose library is open, and the recorded one that was not opened, or None. Not served while locked: a path carries
    the account's name. Reads what the start settled; opens and changes nothing."""
    from src.paths import LAUNCH, data_dir_path

    other = LAUNCH.recorded if LAUNCH.state == "two-libraries" else None
    return {"opened": str(data_dir_path()), "recorded_not_opened": str(other) if other else None}


@functools.lru_cache(maxsize=4)
def _data_folder_scope(folder: str) -> dict:
    from src.safety.data_scope import folder_scope

    try:
        scope = folder_scope(Path(folder))
    except Exception as exc:  # noqa: BLE001 - a notice never breaks the watchdog's endpoint
        log_failure(_LOG, "could not read the data folder's scope", exc, level=logging.DEBUG)
        return {"broad": False, "reason": None}
    # Never the path: this endpoint answers before unlock, and a path carries the account name
    # (tests/test_data_volume.py::test_the_state_endpoint_never_discloses_the_path).
    # R836 S1: the folders an erase removes whole, by the app's own names, from the code's own list (data_scope.WHOLE_DIRS), so the
    # sentence the notice draws can never drift from what the erase does.
    from src.safety.data_scope import WHOLE_DIRS

    return {"broad": scope["broad"], "reason": scope["reason"], "whole_folders": list(WHOLE_DIRS)}


@router.post("/data-volume/close-now")
def data_volume_close_now() -> dict:
    """The countdown's «Close now». Acts only while a disconnection is being handled, so it
    is never a second, unconfirmed power button."""
    from src.safety.data_volume import MONITOR

    if not MONITOR.close_now():
        raise HTTPException(409, "no data-drive disconnection is being handled")
    return {"ok": True}


def _claim_fields(at_rest_state) -> dict:
    p = main_db_path()
    claim, evidence = at_rest_state.claim_with_evidence(p) if p is not None else ("unknown", None)
    return {"at_rest_claim": claim, "at_rest_evidence": evidence}


@router.get("/lock-state")
def lock_state() -> dict:
    from src.database import at_rest_state
    from src.database.connect import have_driver, plaintext_mode

    encrypting = encrypt_at_start_running()  # read first: a run that ends between the two reads is never "waiting, not running"
    state = app_lock_state()
    phase, pid = _wipe_phase() if state == "wipe-unfinished" else (None, None)
    return {
        "state": state,
        # Row 1358: "asked" (the page asks), "running" (process ``wipe_pid`` still erases, nothing to answer), "ended" (since this start; restart), "gone" (the folder is out of reach)
        "wipe": phase,
        "wipe_pid": pid,
        # R821: what may be SAID about the store at rest ("encrypted" only with evidence, else "looks_encrypted"); ``state`` is the
        # lock gate's word, which says whether a key is held, never that it opened the file.
        **_claim_fields(at_rest_state),
        "locked": state in ("locked", "fresh"),
        # Row 1021: a plaintext library this start was asked to encrypt; the page says it is NOT encrypted yet
        "encrypt_at_start": state == "encrypt-at-start",
        # Row 1021: and whether that encryption is running now (the page waits for it to end, never offers the answers again)
        "encrypting": encrypting and state == "encrypt-at-start",
        # Row 1505 (3): one of the stores to encrypt has a second name on the disk, which keeps the unencrypted file (yes or no only)
        "other_names": state == "encrypt-at-start" and not encrypting and bool(at_rest_state.other_names()),
        "plaintext_mode": plaintext_mode(),
        "driver": have_driver(),
        # Threat model, stated wherever the lock surfaces (CLAUDE.md ruling):
        "threat_model": "Protects a seized or copied database file. "
        "It cannot protect a compromised running session.",
    }


def _wipe_phase() -> tuple[str, int | None]:
    from src.safety import wipe_marker

    pid = os.getpid() if control_lane.wiping() else wipe_marker.elsewhere()
    return ("running", pid) if pid is not None else (wipe_marker.phase(), None)


def encrypt_at_start_running() -> bool:
    """Row 1021: whether the encryption asked for at this start is running now."""
    from src.database import encrypt_at_start

    return encrypt_at_start.running()


@router.get("/startup-status")
def startup_status() -> dict:
    """Post-unlock progress for the unlock page's progress view. ``ready`` means the
    corpus is prepared and the Console is safe to enter; ``running`` carries the
    current human phase (an honest label, never a fabricated percentage)."""
    from src.api.startup_status import get_startup

    return get_startup()


def _finish_unlock(wal_state: dict | None = None, verify_ms: float | None = None, pages: dict | None = None) -> None:
    """Open the engine on the now-available key, make the DB queryable, and run the
    slow startup upkeep IN THE BACKGROUND.

    ``verify_ms`` is the caller's own passphrase-verify step. It is timed and reported
    as its own phase because it is not free: on the field's S3 boot the unlock spent
    24.7 s outside every timed phase, and that time was inside exactly this
    connect/close — wal-index recovery, WAL replay, the page-size probe and the
    checkpoint-on-close. Attributed to nothing, it read as unexplained overhead.

    ``wal_state`` is the caller's -wal reading taken BEFORE it opened any connection
    (S0.1). The timer used to take its own reading here, which was worthless on an
    encrypted store: ``unlock()`` verifies the passphrase with a connect/close first,
    and SQLite checkpoints and unlinks the -wal on the last close — so the reading was
    always ``absent``, whatever the previous session had left. A caller that has no
    reading (a fresh store) passes None and the timer says so rather than inventing
    one.

    ``pages`` is the file's size in pages against the database the engine counts, read
    off the verify connection before anything wrote (``src.monitoring.page_reading``):
    the engine's own ``PRAGMA page_count`` (``pages_in_database``, not the header's)
    beside the file's length, kept on the ``open`` line of the storage-events journal.
    A fresh store has none.

    On a large encrypted corpus the upkeep (bounded ANALYZE + catalog seeding + full
    COUNTs that decrypt every page + a cache warm) took long enough to freeze the
    Unlock button — and, on a single worker, any other tab opened meanwhile. So: open
    + ``init_db`` synchronously (fast on an existing store; guarantees the schema is
    queryable before we return), engage airplane mode synchronously (the zero-network
    guarantee must not lag), then run the upkeep off-thread. The unlock page polls
    ``/api/system/startup-status`` and only enters the Console when it reads ``ready``,
    so nothing queries a half-prepared corpus."""
    import os
    import threading

    from src.api.main import _run_startup_upkeep, init_db
    from src.api.startup_status import mark_queryable, set_startup
    from src.database.session import dispose_engine
    from src.monitoring.forensics import UNLOCK_INIT_DB_PHASE

    dispose_engine()  # drop any pre-unlock failed pool state
    set_startup("running", "opening the database", queryable=False)
    # Session forensics (2026-07-09, the 981 s field unlock): record the -wal size
    # BEFORE the first connection (a large WAL predicts recovery time inside it) and
    # time the synchronous phases, so "why was unlock slow" answers itself in the
    # next diagnostics export instead of needing the maintainer's stopwatch.
    _t = _forensic_timer(wal_state=wal_state, pages=pages)
    if verify_ms is not None:
        from src.monitoring.forensics import UNLOCK_VERIFY_PHASE

        _t.add_phase(UNLOCK_VERIFY_PHASE, verify_ms)
    init_db()  # schema self-heal — fast on an existing store; makes the DB queryable
    _t.phase(UNLOCK_INIT_DB_PHASE)
    _t.note_init_db()
    # The corpus is now fully usable — everything the background thread does below
    # (ANALYZE, catalog seed-dedup, COUNTs, cache warm) is best-effort optimization.
    # Tell the unlock page it may enter the Console NOW rather than wait out the whole
    # serial upkeep on a large encrypted corpus (field report: "unlocking takes ages").
    mark_queryable()

    # Engage airplane mode synchronously so there is never a window where the corpus
    # is unlocked but the socket-level guard is not yet installed.
    # The guard whatever OO_NO_SCHEDULER says (R646; OO_AIRPLANE_SOCKET_GUARD=0 is the only opt-out); the engage stays gated, since a
    # headless or test process with OO_NO_SCHEDULER=1 manages the kill switch itself.
    try:
        from src.ingest.airplane import install_airplane_socket_guard

        install_airplane_socket_guard()
    except Exception as exc:  # noqa: BLE001 - never block the unlock on this; the serving gate refuses every request (R644)
        log_failure(_LOG, "could not install the airplane socket guard at unlock", exc, level=logging.ERROR)
    if os.getenv("OO_NO_SCHEDULER", "0") != "1":
        try:
            from src.ingest import activate_kill_switch

            activate_kill_switch()
        except Exception as exc:  # noqa: BLE001 - never block the unlock on this
            log_failure(_LOG, "could not engage airplane mode at unlock", exc, level=logging.WARNING)
    _t.phase("airplane guard")
    _t.finish()  # persist {wal_bytes_before, phases, total_ms} for the next export

    def _upkeep() -> None:
        try:
            _run_startup_upkeep()
            set_startup("ready", "")
        except Exception as exc:  # noqa: BLE001 - report, never crash the thread
            log_failure(_LOG, "post-unlock startup upkeep failed", exc, level=logging.WARNING)
            # The DB is queryable (init_db ran synchronously) even if upkeep hiccuped,
            # so the corpus is usable — report ready rather than trap the user.
            set_startup("ready", "", error=http_detail(exc))

    try:
        threading.Thread(target=_upkeep, name="oo-startup-upkeep", daemon=True).start()
    except Exception as exc:  # noqa: BLE001 - e.g. "can't start new thread" on a machine out of memory
        # The upkeep is best-effort and the store is queryable: a thread that cannot be created must not
        # return a usable app to the lock screen (the caller clears the key on any failure here).
        log_failure(_LOG, "post-unlock startup upkeep could not be started", exc, level=logging.WARNING)
        set_startup("ready", "", error=http_detail(exc))


class _forensic_timer:
    """Times the SYNCHRONOUS unlock phases + the -wal size before the first
    connection, and persists the record via forensics.record_unlock_timing.
    Every step is best-effort: a forensics failure never touches the unlock."""

    def __init__(self, wal_state: dict | None = None, pages: dict | None = None) -> None:
        import time as _time

        self._time = _time
        # The size in pages against the database the engine counts, read by the caller off its verify connection (``page_reading``), or None.
        self._pages = pages
        self._t0 = _time.monotonic()
        self._last = self._t0
        self._phases: list[dict] = []
        self._caller_ms = 0.0
        # The reading is HANDED IN, never taken here (S0.1): by the time this runs the
        # caller has already opened and closed a verify connection, which unlinks the
        # -wal, so a reading taken at this point describes the probe rather than the
        # store. A caller with nothing to hand in gets an explicit "not measured".
        self._wal_state: dict | None = wal_state or {
            "bytes": None,
            "state": "not-measured",
            "reason": (
                "the caller took no -wal reading before opening the store, so this "
                "unlock's WAL component is unmeasured — never reported as zero"
            ),
        }
        # The legacy field keeps its EXACT two-state meaning (present -> size,
        # absent/unreadable/not-measured -> None) so existing readers are byte-unchanged;
        # the state record beside it is what tells those cases apart.
        self._wal = (
            self._wal_state.get("bytes") if self._wal_state.get("state") == "present" else None
        )
        # The per-step time of the init_db call this unlock made (STORE-02), or None.
        self._init_db: dict | None = None

    def note_init_db(self) -> None:
        """Keep the record of the ``init_db`` call THIS thread just made. A restore or a repair running
        ``init_db`` on another thread is not this unlock's, which is why it reads the thread's own record."""
        try:
            from src.database.init_steps import this_thread_record

            self._init_db = this_thread_record()
        except Exception as exc:  # noqa: BLE001 - a missing record is a missing record, never a refused unlock
            log_failure(_LOG, "could not read the init_db step record", exc, level=logging.DEBUG)

    def phase(self, name: str) -> None:
        now = self._time.monotonic()
        self._phases.append({"phase": name, "ms": round((now - self._last) * 1000, 1)})
        self._last = now

    def add_phase(self, name: str, ms: float) -> None:
        """Record a phase the CALLER timed (it happened before this timer existed).
        Its duration is added to the reported total so the phases and the total agree
        — an equation that does not reproduce its own number is worse than none."""
        self._phases.append({"phase": name, "ms": round(float(ms), 1)})
        self._caller_ms += float(ms)

    def finish(self) -> None:
        try:
            from src.monitoring.forensics import record_unlock_timing

            total_ms = round((self._time.monotonic() - self._t0) * 1000 + self._caller_ms, 1)
            # The last ten openings, one line each (the whole step record stays in ``last_unlock`` and the sentinel, once).
            storage_events.note_open(
                "unlock",
                total_ms=total_ms,
                phases=self._phases,
                wal_bytes_before=self._wal,
                init_db=self._init_db,
                pages=self._pages,
            )
            record_unlock_timing(
                {
                    "wal_bytes_before_open": self._wal,
                    "wal_state_before_open": self._wal_state,
                    "phases": self._phases,
                    "synchronous_total_ms": total_ms,
                    **({"init_db_steps": self._init_db} if self._init_db else {}),
                    "method": (
                        "Wall-clock over the SYNCHRONOUS unlock phases (the wait the "
                        "user actually feels), INCLUDING the caller's passphrase-verify "
                        "step; the background upkeep is tracked separately by "
                        "startup-status. The -wal state is the caller's reading taken "
                        "before it opened ANY connection: a WAL present then is replayed "
                        "inside the verify connect and init_db, so a large one predicts "
                        "a slow unlock. An ABSENT -wal says nothing about how the "
                        "previous session ended — any connection, including a "
                        "wrong-passphrase attempt, unlinks it. The forensic reading "
                        "about the previous session is the one taken at boot "
                        "(previous_session.wal_at_boot), not this one."
                    ),
                }
            )
        except Exception as exc:  # noqa: BLE001 - forensics never blocks the unlock
            log_failure(_LOG, "could not record unlock timing", exc, level=logging.DEBUG)


# A log smaller than ``forensics.recovery_floor_bytes()`` is recovered before anyone could read
# a sentence about it (the keyed open's own key derivation is 0.2 to 0.4 s of it), and a log AT the
# ``-wal`` resting ceiling says nothing about pending writes (it is the size an old log was cut back
# to), so the page says nothing; the same bound decides which unlocks count as a measured rate.
def _begin_recovery_notice(wal_state: dict | None) -> int | None:
    """Tell the unlock page what the verify connection is about to do, when it has a large log to
    recover. Never raises: a progress sentence must not be able to refuse an unlock."""
    try:
        from src.api.startup_status import begin_recovery
        from src.monitoring.forensics import recovery_estimate, recovery_floor_bytes

        if not wal_state or wal_state.get("state") != "present":
            return None
        wal = wal_state.get("bytes")
        if not isinstance(wal, int) or wal < recovery_floor_bytes():
            return None
        eta_s, basis = recovery_estimate(wal)
        return begin_recovery(wal, eta_s, basis)
    except Exception as exc:  # noqa: BLE001 - a notice never blocks an unlock
        log_failure(_LOG, "could not record the recovery notice", exc, level=logging.DEBUG)
        return None


def _close_plaintext_serves() -> None:
    """The library was just encrypted in place: close the columnar serves built while it was plaintext, so their DuckDB
    offload folders (plaintext derived data under the data directory) go with them. Never waits, never raises."""
    try:
        from src.scheduler.release import close_serves_after_encryption

        rec = close_serves_after_encryption()
        if rec.get("busy"):
            _LOG.info("encrypt in place: a columnar serve was in use and is closed as soon as it is free (%s)", rec["busy"])
    except Exception as exc:  # noqa: BLE001 - the encryption itself has succeeded; this cleanup must not turn it into a failure
        log_failure(_LOG, "encrypt in place: could not close the columnar serves", exc, level=logging.WARNING)


def _close_serves_of_the_cleared_key() -> None:
    """The passphrase was just cleared after a failed unlock or create: close the columnar serve connections keyed by it (a
    persisted serve keeps the derived key inside DuckDB), without waiting and never raising. Called AFTER the clearing, so a
    refresh that starts now finds no passphrase and cannot reopen the store."""
    from src.scheduler.release import close_serves_for_cleared_key

    close_serves_for_cleared_key()


def _close_after_checkpoint(conn, passphrase: str | None) -> None:
    """Close the verify connection, writing the recovered log back into the database FIRST, through
    ``execute``, and NEVER waiting for a reader.

    MEASURED (sandbox, 600 MiB log, a ticker thread timing its own wake-ups): sqlcipher3's
    ``Connection.close()`` holds the GIL for the whole checkpoint it runs when it closes the last
    connection (2.1 s, worst gap between the ticker's wake-ups 2.1 s), while the same backfill run
    through ``execute`` (a TRUNCATE checkpoint: worst gap between the ticker's wake-ups 0.006 to
    0.023 s; a PASSIVE one measured 1.7 s with worst gap 0.01 s) releases it, and so does stdlib
    sqlite3's own ``close()``. So an encrypted store whose last session left a large log froze the
    whole process -- the event loop included, so not even the unlock page's progress poll could be
    answered -- for as long as the backfill took. How much of the field's 24.7 s unlock was that
    freeze was never measured: the open that recovers the log (1.5 to 3 times the close from a
    cold cache) releases the GIL and was never split from it. With the log already written back,
    ``close()`` has nothing left to hold the GIL for.

    ``busy_timeout`` is set to 0 FIRST. This connection inherits ``connect()``'s 30 s timeout, and a
    TRUNCATE checkpoint with another connection holding a read snapshot (a second process on the
    file, or a POST /unlock on an app that is already unlocked, whose own pooled readers pin the
    log) does not return "busy": it waits the whole timeout holding the WAL write lock, while the
    old ``close()`` simply skipped the checkpoint (measured: 0.00 s against 30.12 s, and a second
    writer failed with "database is locked" after its own 5 s). Waiting is never the fix here
    (``scheduler/hygiene.py`` records the same measurement: the whole hold IS the busy handler).
    A busy or failed checkpoint returns at once and falls back to what ``close()`` always did, so
    this can only make the step answer other requests while it runs. ``passphrase`` is the key the
    connection was opened with, which the process does not hold until the verify has accepted it: the
    driver's words of a failure are written with it (and with what the process holds) taken out."""
    try:
        conn.execute("PRAGMA busy_timeout = 0")
        began = time.monotonic()
        row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        storage_events.note_checkpoint("unlock", truncate=row, seconds=time.monotonic() - began)
        if row is not None and int(row[0]) != 0:
            _LOG.info(
                "verify checkpoint before close was busy (a reader holds the log): "
                "close() does what it always did"
            )
    except Exception as exc:  # noqa: BLE001 - the close below still checkpoints, as it always did
        # WARNING, not DEBUG: a write-back that fails (a full drive, an I/O error) is invisible
        # otherwise -- close() then fails the same way silently, the verify reports success and
        # the notice ends -- and the next thing the person meets is init_db on the same drive.
        # A database driver's error is its class only (R140: the words of an engine can quote what it was handed, so "disk full" and
        # "I/O error" are no longer told apart here; the class is), and any other keeps its words with the typed key out of them
        # BEFORE the first line is taken and cut.
        said = http_detail(exc, "", passphrase, withheld="its text is withheld")
        name = type(exc).__name__
        _LOG.warning(
            "the recovered log could not be written back into the database before the verify "
            "connection closed (%s); close() will try again",
            (said if said.startswith(name) else f"{name}: {said}").splitlines()[0][:200],
        )
    conn.close()


def _end_recovery_notice(token: int | None) -> None:
    try:
        from src.api.startup_status import end_recovery

        end_recovery(token)
    except Exception as exc:  # noqa: BLE001 - as above
        log_failure(_LOG, "could not clear the recovery notice", exc, level=logging.DEBUG)


@router.get("/unlock-progress")
def unlock_progress() -> dict:
    """While a passphrase is being checked: the size of the log the verify connection is
    recovering, this machine's estimate for it with the measurement that estimate came from, and
    the seconds elapsed -- numbers only, and ``{"active": false}`` when no attempt is running.

    It is served while the app is locked (the page that calls it IS the lock screen), so it says
    nothing a locked app may not: no path, no name, only numbers, and only WHILE an attempt is
    running (the record is the process's, not the caller's: any loopback client polling during
    someone's attempt reads it, and reads ``{"active": false}`` otherwise)."""
    from src.api.startup_status import get_recovery

    return get_recovery()


def _refuse_before_the_answer() -> None:
    """Nothing opens beside a start page whose question is not answered yet: a lock page left open in another tab can still send its passphrase."""
    state = app_lock_state()
    if state == "encrypt-at-start":  # row 1021
        raise HTTPException(status_code=409, detail="the library is being encrypted at this start, or waits for the answer on this page")
    if state == "wipe-unfinished":  # row 1358
        raise HTTPException(status_code=409, detail={"running": "An emergency wipe is still running.", "ended": "The emergency wipe has ended.", "gone": "The data folder is not there any more."}.get(
            _wipe_phase()[0], "An emergency wipe did not finish. Finish it?"))


@router.post("/unlock")
def unlock(body: PassphraseBody) -> dict:
    """Unlock an existing encrypted store. Loud on a wrong passphrase;
    unlimited local retries (lockout would be theater on the operator's
    own machine)."""
    from src.database.connect import is_encrypted_file

    p = main_db_path()
    _refuse_before_the_answer()
    if p is None or is_encrypted_file(p) is not True:
        raise HTTPException(status_code=409, detail="this store is not locked")
    if not body.passphrase:
        raise HTTPException(status_code=400, detail="a passphrase is required")
    # ONE attempt at a time: a second one (a reload and a second click, a second tab) waits for the
    # first instead of racing it. Raced, it replaced the first attempt's recovery notice, read the
    # log the first was still recovering (so its own verify was short against a big log, and the
    # rate it then recorded was several times too fast, which the next unlock's page would state
    # as an estimate), and ran ``_finish_unlock`` beside it. Serialised, it starts after the
    # first has written the log back, reads an honest (empty) log and measures nothing.
    with _UNLOCK_ONE_AT_A_TIME:
        _refuse_before_the_answer()
        # Re-asked INSIDE the lock: an attempt that queued behind one that succeeded finds the app
        # already open. Run again, it would dispose the live engine, mark the app unqueryable for the
        # whole verify and start a second start-up upkeep thread beside the first, to prove a
        # passphrase that is already proven. It does not run again; the key it brings is asked of the
        # file below, and that answer is the true one.
        if app_lock_state() == "unlocked-encrypted":
            # "Open" says a key is in memory, NOT that the key in memory opened the file: it is also set at boot from
            # ``OO_DB_PASSPHRASE`` and trusted for the state, and a wrong one reads as open until a connection is made.
            # So no answer here comes from the held key's say-so; "that one was right" is the one false answer that
            # costs the person something later (THE passphrase has no recovery), and every key is asked of the FILE.
            from src.database.connect import get_passphrase

            held = get_passphrase()
            # ``same_passphrase`` answers for every text (a lone surrogate included) and cannot raise, so the compare needs no
            # scrubbing block and no refusal of its own.
            if held is not None and same_passphrase(body.passphrase, held):
                # The held key, submitted again (a stale tab, a double click that lands late): there is nothing to
                # replace and nothing to run again (no engine disposal, no second start-up upkeep thread), so the
                # file is only READ with it, read-only, so that the read cannot fold a leftover log into the file.
                # A wrong held key is refused here as any wrong key is, and the right one, typed next, takes the
                # repair below.
                _file_opens_with(p, body.passphrase)
                return {"unlocked": True, "state": "unlocked-encrypted"}
            # Not the held key: ``_unlock_locked`` verifies it against the file too. A wrong one is refused there
            # (403), and the right one repairs an app that reads as open while it holds a wrong key.
        return _unlock_locked(body, p)


def _file_opens_with(p: Path, passphrase: str) -> None:
    """Prove ``passphrase`` opens the store at ``p`` and change nothing: one READ-ONLY connection, closed. A wrong
    key is the same 403 as in ``_unlock_locked``. No recovery notice, no key swap and no finish: this is a question
    to the file and not an unlock.

    Read-only on purpose, because the app's pool may hold nothing on the file (a held key that was never used, or a
    pool that was disposed): the connection would then be the LAST one on it, and the last connection to close
    checkpoints a leftover ``-wal`` into the file and deletes it, with a wrong key as with the right one, and
    ``PRAGMA query_only`` does not prevent that (measured; see ``connect.connect``). A leftover log is what a crash
    leaves for whoever reads it next, and a question must not consume it. A read-only connection leaves the file and
    its log as they were."""
    from src.database.connect import StoreHeldError, WrongPassphraseError, connect

    try:
        conn = connect(p, key=passphrase, check_same_thread=False, read_only=True)
    except StoreHeldError:
        raise HTTPException(status_code=409, detail=STORE_IN_USE) from None
    except WrongPassphraseError as exc:
        raise HTTPException(
            status_code=403,
            detail=http_detail(exc, "", passphrase, withheld="the passphrase does not open this file (or the file is damaged)"),
        ) from None
    conn.close()


#: Row 154: an open refused because another program holds the store is not a wrong passphrase. On a store whose passphrase cannot
#: be recovered, "the passphrase does not open this file" read here would send a person to doubt the one key they have.
STORE_IN_USE = (
    "another program is using this store right now, so the passphrase could not be checked; close that program and try again"
)


def _unlock_locked(body: PassphraseBody, p: Path) -> dict:
    global _REFUSED_ATTEMPTS
    from src.database.connect import StoreHeldError, WrongPassphraseError, connect, set_passphrase
    from src.monitoring import page_reading

    # The key typed into this request is not held until the verify below has accepted it, so no net that reads what the
    # process holds can know it, and an engine's error can quote the statement that carried it: whatever escapes the block (a
    # verify that fails some other way than a wrong key, a finish that fails after the key was proven right) is written with
    # the key out of it and raised again as a ``RuntimeError`` carrying the scrubbed text.
    with scrub_and_reraise(_LOG, "unlock failed", body.passphrase):
        # S0.1: read the -wal BEFORE the verify connection, because that connection
        # checkpoints and unlinks it. This reading is about the unlock path's own timing;
        # the load-bearing forensic reading is the one record_session_start() takes at
        # boot, which a wrong-passphrase attempt cannot destroy.
        try:
            from src.monitoring.forensics import wal_state_before_open

            _wal_state = wal_state_before_open()
        except Exception:  # noqa: BLE001 - forensics never blocks an unlock
            _wal_state = None
        _recovery_token = _begin_recovery_notice(_wal_state)
        _verify_t0 = time.monotonic()
        try:
            conn = connect(p, key=body.passphrase, check_same_thread=False)
            # The size in pages against the database's, off the connection that just proved the key and before anything writes or
            # checkpoints through it: the encrypted header cannot be read from the file's bytes, so this is where an encrypted
            # store can be read at all. It describes the file the last session left unless a key was REFUSED first (each refusal
            # folds the log into the file), which the reading says. Never raises; a fact (counts only), not a verdict.
            _pages = page_reading.from_connection(conn, p, refused_before=_REFUSED_ATTEMPTS)
            _close_after_checkpoint(conn, passphrase=body.passphrase)
        except StoreHeldError:
            # Not a refused key: nothing was checked, so nothing is counted, and the answer says what holds it.
            raise HTTPException(status_code=409, detail=STORE_IN_USE) from None
        except WrongPassphraseError as exc:
            _REFUSED_ATTEMPTS += 1
            # A wrong key under the floor of what can be taken out of a text (src/monitoring/secret_scrub.py,
            # MIN_SECRET_CHARS) withholds the message whole, so the withheld text is the message's fixed words, not
            # the scrub's "text withheld" notice: a mistyped short key is the lock screen's commonest answer.
            raise HTTPException(
                status_code=403,
                detail=http_detail(exc, "", body.passphrase, withheld="the passphrase does not open this file (or the file is damaged)"),
            ) from None
        finally:
            _end_recovery_notice(_recovery_token)
        _verify_ms = round((time.monotonic() - _verify_t0) * 1000, 1)
        set_passphrase(body.passphrase)
        from src.database.country_form import MigrationUnfinished

        _waits_for_migration = False
        try:
            _said = page_reading.line_of(_pages)
            if _said:
                _LOG.warning("unlock: %s", _said)
            try:
                _finish_unlock(wal_state=_wal_state, verify_ms=_verify_ms, pages=_pages)
            except MigrationUnfinished:
                # Not a failure of this unlock: the store itself waits for ``open-omniscience migrate-countries``. Noted
                # without binding the error, so the answer below is a fixed sentence and never the error's own words.
                _waits_for_migration = True
                raise
        except Exception:
            # A key in memory means "a key is in memory", not "the unlock finished": left there after a failed
            # finish (init_db on a full drive or a damaged file), the app reads as open, a retry is answered from
            # that state without running anything, and the page waits on "opening the database" for ever. Back to
            # locked, as ``create_db`` does, so the retry is a real one.
            set_passphrase(None)
            _close_serves_of_the_cleared_key()
            try:
                # the pool keeps the connections init_db opened with the key; drop them with it
                from src.database.session import dispose_engine

                dispose_engine()
            except Exception as dispose_exc:  # noqa: BLE001 - the retry disposes the engine again before it connects
                # Written through ``log_failure`` with the passphrase out of it, as every handler that holds one is: this
                # function holds ``body.passphrase`` and ``tests/test_p0_validation.py`` reads its handlers.
                log_failure(
                    _LOG, "engine dispose after a failed unlock finish failed", dispose_exc, body.passphrase, level=logging.DEBUG
                )
            if _waits_for_migration:
                # The lock screen shows a 409's own words, where a raised error is an opaque 500.
                # The English is the key unlock.html translates (tests/test_unlock_errors_are_translated.py reads it).
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "a country-form migration of this store started and did not finish, so it cannot be opened yet. Close "
                        "everything that has the store open and run `open-omniscience migrate-countries` in a terminal: it "
                        "resumes where it stopped, and it names the verified safety copy taken before the run began."
                    ),
                ) from None
            raise
        _LOG.info("store unlocked")
        return {"unlocked": True, "state": app_lock_state()}


@router.post("/create-db")
def create_db(body: CreateBody) -> dict:
    """First launch: choose THE passphrase and create the encrypted store.

    The no-recovery note is shown by the page; this endpoint enforces only
    what a server can (length, match) — never strength theater."""
    from src.database.connect import invalidate_header_cache, set_passphrase

    p = main_db_path()
    if p is None:
        raise HTTPException(status_code=409, detail="non-SQLite backend: no at-rest layer here")
    if app_lock_state() != "fresh":
        raise HTTPException(status_code=409, detail="a database already exists")
    if body.passphrase != body.confirm:
        raise HTTPException(status_code=400, detail="passphrases do not match")
    if len(body.passphrase) < _MIN_PASSPHRASE:
        raise HTTPException(status_code=400, detail=f"use at least {_MIN_PASSPHRASE} characters")
    # A lone surrogate cannot be written into the engine's statement: refused with fixed words BEFORE anything is created (as
    # ``release_run`` does), not by ``init_db``'s key step after the engine has opened a connection for it.
    try:
        passphrase_bytes(body.passphrase)
    except ValueError:
        raise HTTPException(status_code=400, detail=UNENCODABLE_PASSPHRASE) from None
    # As in ``_unlock_locked``: the key is not held until the store is created, so what escapes the block is converted.
    with scrub_and_reraise(_LOG, "create failed", body.passphrase):
        set_passphrase(body.passphrase)
        try:
            _finish_unlock()
        except Exception:
            set_passphrase(None)  # leave the fresh state intact on any failure
            _close_serves_of_the_cleared_key()
            raise
        finally:
            # S3.6: the store file now exists (or the attempt touched it), so the
            # cached header is stale either way. In a `finally` on purpose -- a
            # half-created file left by a failure must not be answered for from a
            # cache that still says "fresh".
            invalidate_header_cache()
    _LOG.info("encrypted store created")
    return {"created": True, "state": app_lock_state()}
