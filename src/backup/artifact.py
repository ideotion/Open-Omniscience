"""
The oo-backup-2 artifact: one container that carries EVERYTHING.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Design: docs/design/DB_RELIABILITY_02_DESIGN.md §2. A backup is a single ZIP:

    manifest.json     signed inventory (per-member sha256, corpus stats, schema
                      revision, Merkle root over article hashes, exclusions + why)
    corpus.db         online-backup snapshot of the main database
    custody_log.db    online-backup snapshot of the custody chain (when present)
    <state files>     settings JSONs, annotations, imported-event stores
    logs/...          operational .jsonl logs (D5)
    keys/...          signing keys -- ENCRYPTED ARTIFACTS ONLY (D2): a plaintext
                      backup must never hand out the operator's signing identity

The encrypted variant is the same ZIP passed through the existing OOENC1
AES-256-GCM envelope (src/safety/crypto.py) -- one self-describing format, no
fork. Deliberate exclusions are *listed in the manifest* (wiki dumps, D3),
never silently dropped: an artifact says what it is and what it is not.

Honest limit: the OOENC1 envelope is one-shot AES-GCM, so the encrypted flow
holds the artifact in memory once (the same profile as the pre-existing
encrypted backup). Stated here, not hidden.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from src.backup.regular_file import create_new
from src.monitoring import sentence
from src.paths import data_dir

_LOG = logging.getLogger("backup.artifact")

#: The format this build WRITES. Bumped 2026-09-16 (`oo-backup-2` -> `oo-backup-3`,
#: gate row K) because one artifact gained members an older build would silently
#: drop -- the ring files (Q409 = b), the tentative `keyword_translations` table
#: (Q404) and the fetch/scrape-history member (the Q701 note) -- and because the
#: restore path now normalises country codes on the way in (Q310).
#:
#: ONE BUMP, NEVER TWO. The volume-set container (`volumes.py`'s
#: `_KNOWN_KINDS`) keeps its own independent sequence and is NOT bumped: its
#: slicing, parity and volume manifest are byte-identical to `oo-volumes-2`, so
#: bumping it would tell an older build it cannot read a set it can read
#: perfectly well -- and the honest refusal belongs one layer in, where the
#: members really did change. An older build reassembles a new volume set and
#: then refuses the INNER manifest by name, which is the message an operator can
#: act on ("upgrade the app"), rather than a container it cannot even open.
BACKUP_SCHEMA = "oo-backup-3"

#: Every format this build READS, forever (D7; Q215 ⛔ = a). Membership here is a
#: promise, not a convenience: an operator whose only backup is older must never
#: be stranded, so a literal only ever joins this tuple and never leaves it.
#: Ordered oldest-first so the sequence reads as a history.
ACCEPTED_BACKUP_SCHEMAS: tuple[str, ...] = ("oo-backup-2", "oo-backup-3")

# Data-dir-relative state files carried by every artifact (gap analysis §2 --
# the side files that previously lived OUTSIDE every backup ever taken).
_STATE_FILES = (
    "app_settings.json",
    "scheduler_settings.json",
    "custody_settings.json",
    "safety_settings.json",
    "calendar_feed_checks.json",
    "calendar_feed_imports.json",
)
#: Row 1487 (R1188): the members of ``_STATE_FILES`` that hold this computer's own choices: its connection and proxy, external
#: discovery, public timestamping, automatic collection. A backup is foreign input, and the app reads such a file as saved
#: settings when it has no row for them, so an import never places one (``merge.merge_side_files``).
_SETTINGS_FILES = (
    "app_settings.json",
    "scheduler_settings.json",
    "custody_settings.json",
    "safety_settings.json",
)
_LOG_FILES = (
    "feed_preflight.jsonl",
    "field_test.jsonl",
    "app_errors.jsonl",
    "import_results.jsonl",
    "scheduler_runs.jsonl",
)
_ANNOTATIONS_DIR = "annotations"
#: Row 1079: the held file inside it (src/annotations/store.py WITHHELD_FILE), never part of a backup.
_ANNOTATIONS_WITHHELD = "withheld_mine.json"


def annotation_files(ann: Path) -> list[Path]:
    """The annotation files a backup carries, from the ``annotations`` folder ``ann``: every ``*.json`` but the held file (row 1079). Held
    annotations came from a backup this installation did not sign and wait for the person's choice; the backup they came from still holds
    them. Both backup builders (this module and src/backup/stream_backup.py) take their list from here."""
    return [p for p in sorted(ann.rglob("*.json")) if not (p.parent == ann and p.name == _ANNOTATIONS_WITHHELD)]
_IMPORT_REPORTS_DIR = "import_reports"  # S3.5 (2026-07-23): persisted downloadable
# import/restore reports (src/backup/import_reports.py) -- small, private, generated
# data (never large/re-downloadable, so it belongs HERE, not the large-data folder
# backup's wiki/OSM/model categories) that must ride the encrypted export per the
# field-feedback A1 ruling.
_BULLETIN_EDITIONS_DIR = "bulletin/editions"  # persisted Bulletin editions
# (src/bulletin/store.py). Same class as the import reports above -- small, private,
# generated data that cannot be re-downloaded -- so it rides the encrypted export.
# Unlike them it also has a RESTORE handler (merge.merge_side_files, role
# "bulletin"): exporting a member with nothing on the other side means it is
# carried and silently dropped, which is worse than not carrying it at all.
_KEYS_DIR = "keys"
_CUSTODY_DB = "custody_log.db"
_WIKI_DUMPS_DIR = "wiki_dumps"
_OSM_DIR = "osm_regions"  # offline-map downloads (src/geo/osm_downloads.py)
_MODELS_DIR = "models"  # local AI weights (src/llm/model_store.py, 2026-08-04 move)
_CACHE_DIR = "cache"  # the vLLM server's compute caches (src/llm/vllm_lifecycle.py)
_RUN_LOGS_DIR = "run_logs"  # the import/export run journal (src/backup/runlog.py)

# Source domains under which imported newsletters live (src/api/ingestion.py). A
# backup can EXCLUDE them (maintainer 2026-06-21: re-import fixed .eml to replace
# faulty ones), so the corpus snapshot is filtered to drop their articles.
_NEWSLETTER_DOMAINS = ("newsletters.import.local", "mailbox.import.local")
_SAFE_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")  # guard table names from the schema

_SQLITE_MAGIC = b"SQLite format 3\x00"
_ZIP_MAGIC = b"PK\x03\x04"


class ArtifactError(RuntimeError):
    """Raised when an artifact cannot be built or read safely."""


class BackupSpaceError(ArtifactError):
    """Raised by the disk-space preflight when a backup/restore lacks room to complete —
    so it refuses LOUDLY up front instead of failing mid-write on a full disk (H3)."""


# Safety factor for the single-file CREATE preflight: the corpus DB is snapshotted into a
# temp dir (1x), zipped STORED (~1x), then the encrypted output written (~1x), so peak disk
# is a few times the corpus size. 3x is a conservative floor (state/log/annotation members
# are tiny beside the corpus DB).
_BUILD_SPACE_FACTOR = 3


def preflight_free_space(target: Path, needed: int, *, what: str, suggest_volume: bool = True,
                         should_stop: Callable[[], bool] | None = None) -> None:
    """Refuse LOUDLY (BackupSpaceError, needs-X-vs-Y-free) if ``target``'s filesystem lacks
    ``needed`` bytes, BEFORE any write starts — never a mid-write ENOSPC crash (H3).

    Reuses the folder-backup free-space probe (fails safe to 0 on an unreadable path, so an
    unmountable target fails the preflight rather than being silently written to)."""
    from src.backup.folder_backup import free_bytes, human_bytes
    from src.database.shut_out import wait_for_space

    free = free_bytes(target)
    if needed > free:  # row 1678: a library replaced less than a minute ago may still have been held
        wait_for_space(target, needed - free, should_stop)
        free = free_bytes(target)
    if needed > free:
        # Row 1073 (audit D3-11): the large-data/volume backup is suggested only where it is another way to do the same job (a
        # single-file backup); a restore, or the volume backup itself, is told only to free space or choose another place
        said_what, said_needed, said_free = (
            sentence.judged(what), sentence.judged(human_bytes(needed)), sentence.judged(human_bytes(free))
        )
        if suggest_volume:
            raise BackupSpaceError(
                sentence.said(
                    "Not enough free space for the {what}: needs about {needed}, only {free} free at {target}. Free up "
                    "space or choose another location, or use the large-data/volume backup for a big corpus.",
                    what=said_what, needed=said_needed, free=said_free, target=target,
                )
            )
        raise BackupSpaceError(
            sentence.said(
                "Not enough free space for the {what}: needs about {needed}, only {free} free at {target}. Free up "
                "space or choose another location.",
                what=said_what, needed=said_needed, free=said_free, target=target,
            )
        )


@dataclass
class Member:
    name: str  # zip member name == data-dir-relative path (corpus.db is virtual)
    role: str  # corpus | custody | state | annotations | logs | keys
    path: Path  # source file on disk
    sha256: str = ""
    bytes: int = 0


@dataclass
class StagedArtifact:
    """A verified, unpacked artifact staged on disk -- nothing touched yet."""

    kind: str  # oo-backup-2 | legacy-db | legacy-ooenc
    staging_dir: Path
    corpus_path: Path
    custody_path: Path | None
    manifest: dict | None
    signature_state: str  # verified | bad-signature | unsigned
    origin_fingerprint: str  # the signing key (hex) the file carries, or "unsigned"; a key, never a proven origin (R800)
    members: list[dict] = field(default_factory=list)
    # S6.2: where the artifact's large public files (wiki dumps / OSM extracts / model
    # weights) go back to, when it carries any. Empty for every artifact written before
    # they could ride inside one, and for every restore that is not asked to place them.
    file_members: list[dict] = field(default_factory=list)
    #: R729: ``lane_members`` from the volume manifest (living-source stores), merged after the corpus.
    lane_members: list[dict] = field(default_factory=list)
    hash_failures: list[str] = field(default_factory=list)
    # True when the uploaded artifact was OOENC1-wrapped (AES-256-GCM at rest) and
    # had to be decrypted to read it. Surfaced in the restore preview so the operator
    # can SEE a backup is genuinely encrypted (field test 2026-06-19 P0-2 doubt).
    encrypted: bool = False
    # Stage-A (decrypt/reassemble) wall-seconds, keyed by sub-step name (field-
    # feedback Session A §4, "instrument first"). Empty dict = never measured
    # (a plain default, backward-compatible with every pre-existing call site
    # that builds a StagedArtifact by hand). run_restore folds these into its
    # own report["timings"]["stages"] under a "stage_a:" prefix.
    stage_a_timings: dict[str, float] = field(default_factory=dict)
    # R448: the passphrases the carried key files (role "keys") may be wrapped under, most likely first: the source
    # corpus's passphrase when the operator gave one, then the backup's. The restore opens each carried key with them
    # and wraps it again under THIS install's passphrase (merge._restore_key_members). Secrets: never in a repr, a
    # comparison, a log or a report; empty for every artifact that carries no keys (a plaintext one never does).
    key_passphrases: tuple[str, ...] = field(default=(), repr=False, compare=False)
    # What each of ``key_passphrases`` was given as, in the same order: "corpus", "backup", or "backup and corpus" (one
    # passphrase given as both). Names, never a secret: the import report says which one a still-encrypted key needs.
    key_passphrase_roles: tuple[str, ...] = field(default=(), repr=False, compare=False)
    #: Row 432: the fixed words of a custody log refused for its schema when it was staged (it is then left out, as the
    #: merge leaves out one it refuses itself); ``None`` when there was none or it was kept.
    custody_refused: str | None = None
    #: R873: a corpus segment member that could not be staged or failed its checksum, by member name, with a fixed
    #: reason ("damaged"). Never a hash failure of the artifact: a segment is not a critical member, so the restore goes
    #: on without it and names it with its article count (``segment_report``).
    segment_problems: dict[str, str] = field(default_factory=dict)
    #: R873: what became of each corpus segment the backup lists, filled when the staged corpus is prepared
    #: (``segment_restore.fold_segments``); ``None`` for a backup without segment files.
    segment_report: dict | None = None

    def member_paths(self, role: str, *, keep_links: bool = False) -> list[tuple[str, Path]]:
        """``(name, staged path)`` of each member of ``role``, its name spelled with "/" whatever build wrote it (:func:`member_name`).
        A name that would leave the staging folder is skipped, never joined. A member that is not there is skipped;
        ``keep_links`` keeps one that is a link, even a broken one, so a reader that refuses links can list it as
        not read (row 384) rather than drop it unseen."""
        out = []
        for m in self.members:
            if m.get("role") == role:
                p = member_path(self.staging_dir, m["name"])
                if p is not None and (os.path.lexists(p) if keep_links else p.exists()):
                    out.append((member_name(m["name"]), p))
        return out


#: R800 (row 340): what a backup's signature can be said to show about its signer. The key that
#: signed is carried by the same file, so a verified signature proves only that the content is
#: unchanged since it was signed -- never where it came from. The one comparison the app can make is
#: with ITS OWN signing key, so these are the only statements it makes about a signer:
#: ``this-installation`` (the key equals this installation's), ``another-installation`` (it does
#: not; a statement of fact, never a tampering warning), ``not-compared`` (this installation's key
#: could not be read, so no comparison was made), ``unsigned`` and ``bad-signature`` (where the live
#: state is known), and ``unverified`` (row 345: a stored record that cannot tell unsigned from a
#: signature that did not match -- every "unsigned" row merged before ``bad-signature`` was stored).
SIGNER_RELATIONS = (
    "this-installation", "another-installation", "not-compared", "unsigned", "bad-signature", "unverified",
)


def this_installation_key() -> str | None:
    """This installation's public signing key (hex), or None when it has none or it cannot be read.

    Read-only: a display never creates a key (see ``existing_public_key_hex``)."""
    try:
        from src.reporting.evidence import existing_public_key_hex

        return existing_public_key_hex()
    except Exception:  # noqa: BLE001 - an unreadable key is "not compared", never a guess
        return None


def signer_relation(signer_key: str | None, local_key: str | None) -> str:
    """One of ``SIGNER_RELATIONS`` for a STORED signer value, compared at display time with
    ``local_key`` (``this_installation_key()``). Stored values ("unsigned", "bad-signature",
    "unknown-origin", a key) are read as they are and never rewritten (R755). A stored value that is
    not a key reads as ``bad-signature`` when it says so, else ``unverified``: an "unsigned" row may
    have held a signature that did not match (row 345)."""
    key = (signer_key or "").strip().lower()
    if key == "bad-signature":
        return "bad-signature"
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        return "unverified"
    if not local_key:
        return "not-compared"
    same = _is_this_installations_key(key, local_key)
    if same is None:
        return "not-compared"
    return "this-installation" if same else "another-installation"


def _is_this_installations_key(key: str, local_key: str) -> bool | None:
    """THE one place the comparison is made: ``evidence.is_this_installations_key`` (R801), which also counts a key a
    restore placed as another installation's while its restored-key marker exists. ``local_key`` is the public key
    the caller already read, so a list of backups reads this installation's key once."""
    from src.reporting.evidence import is_this_installations_key

    return is_this_installations_key(key, own=local_key.strip().lower())


def member_name(name: str) -> str:
    """A manifest member name spelled with "/". Builds before row 109 wrote the annotations, import reports, bulletins and keys of a backup
    made on Windows with "\\" (``str`` of a relative path), while their zip entries were spelled with "/" (``zipfile`` converts ``os.sep``):
    read back as written, such a member was "missing from archive" on every other system, and a bulletin or import report was refused even
    on Windows (its folder check compares with "/"). No member name this app writes holds a "\\" of its own."""
    return name.replace("\\", "/")


def member_path(staging: Path, name: str) -> Path | None:
    """Where member ``name`` sits under ``staging``, or None for a name that is absolute or climbs out (``..``) once spelled with "/":
    the extraction already refused such a zip entry, but a manifest name is joined here, and a "\\" that becomes "/" must not open a
    way out that the literal name did not have."""
    parts = PurePosixPath(member_name(name)).parts
    if not parts or parts[0].startswith("/") or ".." in parts or not all(member_segment_is_safe(seg) for seg in parts):
        return None
    out = staging / "/".join(parts)  # ONE string: joinpath re-reads each part, and on Windows a "C:x" part replaces what came before
    return out if out.is_relative_to(staging) else None


def member_segment_is_safe(seg: str) -> bool:
    """False for a path segment Windows reads as a drive or a root ("C:", "C:x", "\\server"): ANY segment, not only the first, since a
    drive-relative segment after the first one still moves a join onto that drive. NUL never is safe. On Windows, also false for every
    segment Windows reads as something other than its plain name (row 601, :mod:`src.backup.windows_names`): a ":" anywhere ("b:s"
    writes the stream "s" of file "b"), a reserved device name ("NUL", "con.txt"), a trailing dot or space, a character no Windows
    name holds. Elsewhere those are plain names."""
    from src.backup.windows_names import segment_unsafe_here

    w = PureWindowsPath(seg)
    return "\0" not in seg and not w.drive and not w.root and not segment_unsafe_here(seg)


def key_passphrases_for(corpus_passphrase: str | None, backup_passphrase: str | None) -> tuple[str, ...]:
    """The value of :attr:`StagedArtifact.key_passphrases` for a restore given these two: each one given, once, the
    corpus's first (a key is wrapped under its install's database passphrase unless ``OO_KEY_PASSPHRASE`` was set)."""
    return tuple(p for p, _role in _given_key_passphrases(corpus_passphrase, backup_passphrase))


def give_key_passphrases(staged: StagedArtifact, corpus_passphrase: str | None, backup_passphrase: str | None) -> None:
    """Set :attr:`StagedArtifact.key_passphrases` and :attr:`StagedArtifact.key_passphrase_roles` together."""
    given = _given_key_passphrases(corpus_passphrase, backup_passphrase)
    staged.key_passphrases = tuple(p for p, _role in given)
    staged.key_passphrase_roles = tuple(role for _p, role in given)


def _given_key_passphrases(corpus_passphrase: str | None, backup_passphrase: str | None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p, role in ((corpus_passphrase, "corpus"), (backup_passphrase, "backup")):
        if not p:
            continue
        for i, (q, _role) in enumerate(out):
            if q == p:
                out[i] = (q, "backup and corpus")
                break
        else:
            out.append((p, role))
    return out


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_sqlite(src: Path, dest: Path) -> Path:
    """Consistent PLAINTEXT snapshot of ANY store (WAL-safe; encrypted sources
    are exported -- artifact members are portable plaintext by design, the
    artifact's own OOENC1 envelope being their at-rest protection)."""
    from src.database.connect import snapshot_to_plaintext

    return snapshot_to_plaintext(src, dest)


def _corpus_stats(corpus_snapshot: Path) -> dict:
    """Per-table counts + the Merkle root over (id, hash) of every article --
    the artifact-level authentication hash for the article set (design §2)."""
    from src.crypto.merkle_tree import compute_merkle_root
    from src.database.read_only_uri import open_plain_read_only
    from src.reporting.evidence import canonical_bytes

    conn = open_plain_read_only(corpus_snapshot)
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'article_fts%'"
            )
        ]
        counts = {}
        for t in tables:
            counts[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]  # noqa: S608  # nosec B608 # identifier from the fixed member map, never input
        leaves = [
            hashlib.sha256(canonical_bytes({"id": rid, "hash": h})).hexdigest()
            for rid, h in conn.execute("SELECT id, hash FROM articles ORDER BY id")
        ]
        root = compute_merkle_root(leaves) if leaves else None
    finally:
        conn.close()
    return {"tables": counts, "articles_merkle_root": root}


def _excluded_inventory() -> list[dict]:
    """What this artifact deliberately does NOT contain, and why (manifest-listed,
    never silent -- D3).

    Large, re-downloadable artifact directories are excluded BY CONSTRUCTION (never
    collected as members), which ALSO means an in-progress download (a partial file in
    one of these dirs) can never end up in a backup half-written (maintainer 2026-06-21:
    ongoing downloads must not be backed up to avoid corruption). They are listed here
    so the omission is transparent + re-fetchable after restore.
    """
    out: list[dict] = []
    for name, why in (
        (_WIKI_DUMPS_DIR, "re-downloadable offline Wikipedia dumps (design D3); "
                          "re-download via Settings after restore"),
        (_OSM_DIR, "re-downloadable offline-map (OSM) region extracts; in-progress "
                   "downloads are never backed up — re-download via Settings after restore"),
        # Both moved INSIDE data_dir() after this list was written, so both were being
        # excluded by construction and not said. An omission the manifest does not name
        # is exactly the silence D3 exists to prevent, and these are the two largest
        # things in the folder an operator will find there.
        (_MODELS_DIR, "re-downloadable local AI weights (Ollama models, vLLM/Hugging Face "
                      "weights); carried by the large-data folder backup instead, or "
                      "re-download via Settings → AI after restore"),
        (_CACHE_DIR, "the vLLM server's compute caches (Triton, torch Inductor, CUDA JIT, "
                     "vLLM's own roots) — rebuilt automatically on the next run, so there "
                     "is nothing to restore"),
        # DAT-09, decided 2026-09-07. This was excluded by construction and UNDECIDED in
        # writing ("probably no"), which is not a state a data-safety boundary should be
        # left in -- so it is decided here and named, for four reasons, the last of which
        # is the one that makes carrying it actively wrong rather than merely wasteful:
        #   * SIZE. The journal's size tracks how much there was to diagnose, not how much
        #     corpus there is: one 24 h merge took this directory from 11 MB to 1.6 GB.
        #     An artifact whose weight is set by someone else's worst night is not a
        #     backup of anything.
        #   * SCOPE. It is a MACHINE-LOCAL forensic record -- this box's beats, its child
        #     CPU samples, its stalls. It says nothing about the corpus, which is what a
        #     restore is for.
        #   * REACH. It already leaves the machine the way it should: the diagnostics
        #     bundle carries the bounded reads (run-journal.json, merge-diag.json), which
        #     is a channel with a ceiling and a reader.
        #   * AND THE DECIDING ONE. `promote_incomplete_runs` reads this directory AT BOOT
        #     to mark journals that never reached `run_end`. A restored FOREIGN journal
        #     would therefore make another machine's crashed run read as this one's -- and
        #     the absence of a terminal marker IS the evidence, so the damage is to the
        #     one signal the journal exists to carry.
        (_RUN_LOGS_DIR, "this machine's own import/export run journal — forensics about "
                        "THIS box, not about the corpus; unbounded in size (one 24 h merge "
                        "wrote 1.6 GB); already exported, bounded, in the diagnostics "
                        "bundle. Restoring a foreign journal would make another machine's "
                        "crashed run read as this one's at the next boot"),
    ):
        d = data_dir() / name
        if d.is_dir():
            files = [p for p in d.rglob("*") if p.is_file()]
            if files:
                out.append(
                    {
                        "name": name,
                        "reason": why,
                        "files": len(files),
                        "bytes": sum(p.stat().st_size for p in files),
                    }
                )
    return out


def _delete_in(cur: sqlite3.Cursor, table: str, col: str, ids: list[int]) -> None:
    """DELETE FROM <table> WHERE <col> IN (ids), chunked under SQLite's variable cap.
    ``table``/``col`` come from the schema (PRAGMA), validated as plain identifiers."""
    if not (_SAFE_TABLE.match(table) and _SAFE_TABLE.match(col)):
        return
    for i in range(0, len(ids), 900):
        chunk = ids[i : i + 900]
        q = ",".join("?" * len(chunk))
        cur.execute(f"DELETE FROM {table} WHERE {col} IN ({q})", chunk)  # noqa: S608  # nosec B608 # table/col validated against _SAFE_TABLE; values are bound params


def _drop_newsletter_articles(db_path: Path, *, foreign: bool = False) -> int:
    """Remove imported-newsletter articles from a corpus snapshot copy (a staged copy the import keyed is opened with
    its key, R829 A).

    Operates ONLY on the disposable backup snapshot (never the live DB). Deletes the
    newsletter-source articles AND every dependent row (any table with an ``article_id``
    column — all FKs to articles.id use that name), so the restore's foreign_key_check
    finds no orphans. The empty source rows are LEFT (harmless; a future re-import of
    fixed .eml re-attaches to them). Returns the number of articles dropped.

    ``foreign=True`` (a backup being IMPORTED): the copy's triggers and views are dropped first
    (:func:`staged_key.disarm_staged`, row 432), whatever path led here, so no DELETE below runs a body the backup
    wrote. The export path keeps them: there the copy is our own snapshot, and its search-index triggers are what
    purge the newsletters' words before the ``optimize`` merge.
    """
    from src.backup.staged_key import check_staged_schema, disarm_staged, open_staged

    if foreign:
        disarm_staged(db_path)  # row 432: raises on anything it could not remove; nothing is deleted then

    con = open_staged(db_path, read_only=False)  # keyed when the import sealed it (R829 A)
    try:
        if not foreign:
            # Row 548: the export's copy is this app's own snapshot of its store (``_collect_members``, in the backup's
            # private work folder), and its search-index delete trigger calls the app's functions (oo_fts_norm since
            # Q506/Q507). The open registered none and left trusted_schema off, so every export without newsletters
            # failed with "no such function" (then "unsafe use") before deleting anything, 0.5.0 included. Registering
            # runs no SQL; trusted_schema goes on only right after the schema check below has refused any trigger, view
            # or virtual table the app does not make, on this connection, which is closed when the filter ends. The
            # triggers that run are then the ones the live store runs on every delete. An imported copy (foreign) has
            # its triggers dropped above and never gets trusted_schema.
            from src.database import fts_norm

            fts_norm.register(con)
        check_staged_schema(con)  # before a DELETE could fire a trigger the backup carried (R829 A1)
        if not foreign:
            con.execute("PRAGMA trusted_schema = ON")
        return _drop_newsletter_rows(con)
    finally:
        con.close()


def _keywords_of_articles(cur: sqlite3.Cursor, tables: list[str], art_ids: list[int]) -> list[int]:
    """The keyword ids the given articles mention, read before their mentions are deleted (row 429). Empty when the
    copy has no mentions table of the app's shape."""
    if "keyword_mentions" not in tables:
        return []
    if not {"keyword_id", "article_id", "count"} <= {c[1] for c in cur.execute("PRAGMA table_info(keyword_mentions)")}:
        return []  # a copy whose mention table is not the app's: nothing this function knows how to recount
    out: set[int] = set()
    for i in range(0, len(art_ids), 900):
        chunk = art_ids[i : i + 900]
        q = ",".join("?" * len(chunk))
        out.update(
            r[0]
            for r in cur.execute(
                f"SELECT DISTINCT keyword_id FROM keyword_mentions WHERE article_id IN ({q})", chunk  # noqa: S608  # nosec B608 # q is only ?-placeholders
            )
        )
    return sorted(out)


def _recount_keywords(cur: sqlite3.Cursor, keyword_ids: list[int]) -> None:
    """Set ``mention_count``/``article_count`` of the given keywords in a snapshot copy to what its remaining mentions
    say (row 429): the delete above took the newsletter articles' mentions out, and a counter that still counted them
    would travel in the backup. The same arithmetic as the live sweep: the sum of ``count`` and the number of distinct
    articles over mentions whose article is not quarantined (R101; a copy from a build without the column counts all).
    Column-tolerant, like the rest of this function: a copy without the counter columns is left as it is."""
    if not keyword_ids:
        return
    kw_cols = {c[1] for c in cur.execute("PRAGMA table_info(keywords)")}
    if not {"mention_count", "article_count"} <= kw_cols:
        return
    art_cols = {c[1] for c in cur.execute("PRAGMA table_info(articles)")}
    live = " AND m.article_id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)" if "quarantined" in art_cols else ""
    for i in range(0, len(keyword_ids), 900):
        chunk = keyword_ids[i : i + 900]
        q = ",".join("?" * len(chunk))
        cur.execute(
            "UPDATE keywords SET "  # noqa: S608  # nosec B608 # live is one of two module literals; q is only ?-placeholders
            f"mention_count = COALESCE((SELECT SUM(m.count) FROM keyword_mentions m WHERE m.keyword_id = keywords.id{live}), 0), "
            f"article_count = (SELECT COUNT(DISTINCT m.article_id) FROM keyword_mentions m WHERE m.keyword_id = keywords.id{live}) "
            f"WHERE id IN ({q})",
            chunk,
        )


def _days_of_articles(cur: sqlite3.Cursor, tables: list[str], art_ids: list[int]) -> list[str]:
    """The ``observed_on`` days of the given articles' mentions, read before the mentions are deleted (row 430). Empty
    when the copy holds no per-day keyword counts to correct, or no mention table of the app's shape."""
    if not {"keyword_mentions", "keyword_day_counts"} <= set(tables):
        return []
    if "observed_on" not in {c[1] for c in cur.execute("PRAGMA table_info(keyword_mentions)")}:
        return []
    out: set[str] = set()
    for i in range(0, len(art_ids), 900):
        chunk = art_ids[i : i + 900]
        q = ",".join("?" * len(chunk))
        out.update(
            str(r[0])
            for r in cur.execute(
                f"SELECT DISTINCT observed_on FROM keyword_mentions WHERE article_id IN ({q}) AND observed_on IS NOT NULL",  # noqa: S608  # nosec B608 # q is only ?-placeholders
                chunk,
            )
        )
    return sorted(out)


def _recount_days(cur: sqlite3.Cursor, tables: list[str], days: list[str]) -> None:
    """Rebuild the per-day keyword counts of the given days in a snapshot copy from its remaining mentions (row 430).

    ``keyword_day_counts`` holds ``SUM(count)`` per day and keyword. Left as it was, a backup taken without newsletters
    would still carry, per keyword and day, the counts of the newsletter mentions it left out. A restore never merges
    this table (it is rebuilt after the epoch bump), so this is about what the FILE holds, not about a wrong figure on
    screen. Each day is rebuilt WHOLE with the table's own arithmetic (``src/analytics/day_counts.py``: the sum over
    mentions whose article is not quarantined, R101), and its stale mark, which the delete trigger set, is cleared."""
    if not days:
        return
    cols = {c[1] for c in cur.execute("PRAGMA table_info(keyword_day_counts)")}
    if not {"observed_on", "keyword_id", "mentions"} <= cols:
        return
    art_cols = {c[1] for c in cur.execute("PRAGMA table_info(articles)")}
    live = " AND article_id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)" if "quarantined" in art_cols else ""
    for day in days:
        if cur.execute("SELECT 1 FROM keyword_day_counts WHERE observed_on = ? LIMIT 1", (day,)).fetchone() is None:
            continue  # a day the table never built holds nothing to correct, and stays for its own build to write
        cur.execute("DELETE FROM keyword_day_counts WHERE observed_on = ?", (day,))
        cur.execute(
            "INSERT INTO keyword_day_counts (observed_on, keyword_id, mentions) "  # noqa: S608  # nosec B608 # live is one of two module literals
            f"SELECT observed_on, keyword_id, SUM(count) FROM keyword_mentions WHERE observed_on = ?{live} GROUP BY keyword_id",
            (day,),
        )
        if "keyword_day_dirty" in tables:
            cur.execute("DELETE FROM keyword_day_dirty WHERE observed_on = ?", (day,))


def _merge_fts_index(con) -> bool:
    """Make the search index forget the deleted articles' text. ``article_fts`` is an external-content
    FTS5 table: deleting an article writes a delete marker and leaves its postings and its terms in the
    index's segments until a merge, and neither VACUUM nor ``sqlcipher_export`` removes them (measured:
    a newsletter's unique words were still in the file after both). ``optimize`` merges every segment
    into one, which drops them. Returns whether there was an index to merge; a failure propagates, so a
    backup that promised to leave newsletters out does not carry their words in its search index."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'article_fts' AND type = 'table'").fetchone():
        return False
    con.execute("INSERT INTO article_fts(article_fts) VALUES('optimize')")
    return True


def _drop_newsletter_rows(con, *, vacuum: bool = True) -> int:
    """The connection-level core of :func:`_drop_newsletter_articles`, so the
    streaming backup can filter an ENCRYPTED disposable snapshot through a keyed
    SQLCipher connection (plaintext never staged at backup time). The caller owns
    (and closes) the connection.

    ``vacuum=False`` leaves the file's free pages where they are: an ENCRYPTED copy is rewritten
    into a fresh file by the caller instead (``src/backup/newsletter_export.py``), because VACUUM
    builds its whole new copy in SQLCipher's in-memory temp store."""
    cur = con.cursor()
    marks = ",".join("?" * len(_NEWSLETTER_DOMAINS))
    src_ids = [r[0] for r in cur.execute(
        f"SELECT id FROM sources WHERE domain IN ({marks})", _NEWSLETTER_DOMAINS)]  # noqa: S608  # nosec B608 # marks is only ?-placeholders; domains are bound params
    # SINCE THE WRITE-PATH AUTO-ATTACH (Q1151) THE BUCKET IS NO LONGER THE WHOLE SET, and
    # getting this wrong is a PRIVACY regression, not a counting one: a user who unticks
    # "include newsletters" would have every AUTO-ATTACHED newsletter body written into the
    # backup anyway, because it now sits under its publisher's source. The column is the only
    # record that those articles arrived by email.
    #
    # Column-tolerant on purpose: this runs against an arbitrary snapshot, including one taken
    # by an older build that has no such column. Absent column -> bucket-only, which is
    # exactly correct for a snapshot in which nothing was ever auto-attached.
    has_col = any(
        r[1] == "newsletter_attached_via" for r in cur.execute("PRAGMA table_info(articles)")
    )
    art_ids: list[int] = []
    if src_ids:
        sq = ",".join("?" * len(src_ids))
        art_ids += [r[0] for r in cur.execute(
            f"SELECT id FROM articles WHERE source_id IN ({sq})", src_ids)]  # noqa: S608  # nosec B608 # sq is only ?-placeholders; ids are bound params
    if has_col:
        art_ids += [r[0] for r in cur.execute(
            "SELECT id FROM articles WHERE newsletter_attached_via IS NOT NULL")]
    art_ids = sorted(set(art_ids))
    if not art_ids:
        return 0
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    touched = _keywords_of_articles(cur, tables, art_ids)
    days = _days_of_articles(cur, tables, art_ids)
    for t in tables:
        if t == "articles" or not _SAFE_TABLE.match(t):
            continue
        cols = [c[1] for c in cur.execute(f"PRAGMA table_info({t})")]  # noqa: S608  # nosec B608 # t validated against _SAFE_TABLE (from the schema, not input)
        if "article_id" in cols:
            _delete_in(cur, t, "article_id", art_ids)
    _delete_in(cur, "articles", "id", art_ids)
    if any(t.startswith("article_fts_top") for t in tables):
        # Row 1106: the search top lists go from the copy whole (derived; the restored library builds them again when idle).
        # Recounting them was not enough: their per-word totals, bounds and watermarks were still taken over the newsletters,
        # and a copy's tables may be of another layout. Dropping needs neither.
        from src.database import fts_top

        fts_top.drop_all(con)
    _recount_keywords(cur, touched)
    _recount_days(cur, tables, days)
    _merge_fts_index(con)
    con.commit()
    if vacuum:
        cur.execute("VACUUM")
        con.commit()
    return len(art_ids)


#: Where the ring members live inside the artifact. The SHIPPED half and the LOCAL
#: half are separated in the NAME because they are restored by opposite rules, and a
#: rule that depends on which file a member happens to be should be readable from the
#: member itself rather than from a lookup somewhere else.
_RINGS_SHIPPED_PREFIX = "rings/shipped/"
_RINGS_LOCAL_PREFIX = "rings/local/"


def _ring_members(base: Path) -> list[Member]:
    """Every cross-language keyword ring this install holds (Q409 = b, gate row K).

    "ALL rings, including shipped." Until now the rings lived in ``configs/`` and rode
    no backup at all, so an artifact recorded a corpus without recording the vocabulary
    that grouped it -- and a ring retired by a later release took the meaning of an old
    backup's groupings with it.

    The SHIPPED files are carried for exactly that reason and are never placed on
    restore (see ``_restore_ring_members``); the LOCAL file is the operator's own and
    is. Both are here because Q409 = b says all of them, and because a member that is
    only ever evidence is still evidence.

    Cost, measured rather than implied: 6.4 KB curated + 556 KB generated on the
    shipped set as of 2026-09-16, against a 2 GiB single-file cap.
    """
    from src.analytics.equivalence import local_rings_path, shipped_rings_paths

    out: list[Member] = []
    for path in shipped_rings_paths():
        if path.exists():
            out.append(Member(f"{_RINGS_SHIPPED_PREFIX}{path.name}", "rings", path))
    local = local_rings_path()
    if local.exists():
        out.append(Member(f"{_RINGS_LOCAL_PREFIX}{local.name}", "rings", local))
    return out


def _stage_json_report(src: Path, dst: Path) -> None:
    """Copy the JSON document ``src`` to ``dst`` with the held passphrase taken out of every value in it, or a withheld stub when it cannot."""
    from src.monitoring.secret_scrub import scrubbed_value

    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        doc = scrubbed_value(json.loads(src.read_text(encoding="utf-8")))
        if not isinstance(doc, (dict, list)):
            raise ValueError("could not be checked")
        text = json.dumps(doc, indent=2, default=str)
    except (ValueError, RecursionError):  # not valid JSON or UTF-8, or not checkable: nothing of it is carried
        text = json.dumps({"withheld": "this report could not be read as JSON, so it could not be checked for the passphrase and is not carried"})
    dst.write_text(text, encoding="utf-8")


def _collect_members(
    include_keys: bool, tmp_dir: Path, include_newsletters: bool = True
) -> list[Member]:
    """Snapshot the databases into tmp_dir and inventory every side file."""
    from src.backup.sqlite_backup import live_db_path
    from src.monitoring.secret_scrub import scrubbed_copy

    members: list[Member] = []

    corpus_snap = tmp_dir / "corpus.db"
    snapshot_sqlite(live_db_path(), corpus_snap)
    if not include_newsletters:
        _drop_newsletter_articles(corpus_snap)  # filter the disposable copy only
    members.append(Member("corpus.db", "corpus", corpus_snap))

    custody_src = data_dir() / _CUSTODY_DB
    if custody_src.exists():
        custody_snap = tmp_dir / _CUSTODY_DB
        snapshot_sqlite(custody_src, custody_snap)
        members.append(Member(_CUSTODY_DB, "custody", custody_snap))

    base = data_dir()
    for m in _ring_members(base):
        members.append(m)
    for name in _STATE_FILES:
        p = base / name
        if p.exists():
            members.append(Member(name, "state", p))
    for name in _LOG_FILES:
        p = base / name
        if p.exists():
            # a record file that LEAVES the install: copied line by line through the scrub, so a backup (possibly unencrypted) never holds a
            # held passphrase that an older build wrote into a log
            staged_log = tmp_dir / "logs" / name
            scrubbed_copy(p, staged_log)
            members.append(Member(f"logs/{name}", "logs", staged_log))
    ann = base / _ANNOTATIONS_DIR
    if ann.is_dir():
        for p in annotation_files(ann):
            members.append(Member(p.relative_to(base).as_posix(), "annotations", p))
    reports = base / _IMPORT_REPORTS_DIR
    if reports.is_dir():
        for p in sorted(reports.rglob("*.json")):
            # A report of what an import did carries the error text of what failed: written scrubbed by this build, but a report an older
            # build left can hold a passphrase an engine quoted, and a backup (possibly unencrypted) is where it would leave the install.
            # It is a JSON DOCUMENT, so it is checked as one (parsed, every value checked, written again): a line-by-line copy would
            # rewrite a number or a key that the passphrase happens to be, and tear the document. One that does not parse is withheld
            # whole and says so. Size and sha are taken on the staged copy.
            rel = p.relative_to(base).as_posix()
            staged_report = tmp_dir / rel
            _stage_json_report(p, staged_report)
            members.append(Member(rel, "import_reports", staged_report))
    editions = base / _BULLETIN_EDITIONS_DIR
    if editions.is_dir():
        for p in sorted(editions.rglob("*.json")):
            members.append(Member(p.relative_to(base).as_posix(), "bulletin", p))
    if include_keys:
        keys = base / _KEYS_DIR
        if keys.is_dir():
            for p in sorted(keys.iterdir()):
                if p.is_file():
                    members.append(Member(p.relative_to(base).as_posix(), "keys", p))
    return members


# --------------------------------------------------------------------------- #
#  Write
# --------------------------------------------------------------------------- #
def _build_backup_zip(
    tmp_dir: Path, *, include_keys: bool, include_newsletters: bool
) -> tuple[Path, dict]:
    """Collect members, build + Ed25519-sign the manifest, and write the oo-backup-2 ZIP
    into ``tmp_dir``. Returns (zip_path, signed envelope). Shared by
    write_backup_v2 (no product caller, A-022) and the volume-set backup (write_volume_backup)."""
    from src.reporting.evidence import (
        canonical_bytes,
        load_or_create_signing_key,
        public_key_hex,
    )
    from src.utils.export_envelope import app_version

    # Materialise the signing key BEFORE collecting members: a first-ever encrypted
    # backup must carry the very key that signs its manifest.
    key = load_or_create_signing_key()
    members = _collect_members(include_keys, tmp_dir, include_newsletters)
    for m in members:
        m.sha256 = _sha256_file(m.path)
        m.bytes = m.path.stat().st_size

    from src.database.migrate import file_revision

    corpus_snap = next(m for m in members if m.role == "corpus").path
    manifest = {
        "backup_schema": BACKUP_SCHEMA,
        "app_version": app_version(),
        "alembic_rev": file_revision(corpus_snap),
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "encrypted": include_keys,
        "keys_included": include_keys,
        "members": [
            {"name": m.name, "role": m.role, "sha256": m.sha256, "bytes": m.bytes}
            for m in members
        ],
        "excluded": _excluded_inventory(),
        "corpus": _corpus_stats(corpus_snap),
    }
    envelope = {
        "manifest": manifest,
        "signature": key.sign(canonical_bytes(manifest)).hex(),
        "public_key": public_key_hex(key),
        "algorithm": "ed25519",
    }

    zip_path = tmp_dir / "artifact.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(
            "manifest.json",
            json.dumps(envelope, ensure_ascii=False, indent=1),
            compress_type=zipfile.ZIP_DEFLATED,
        )
        for m in members:
            # Databases are stored uncompressed (they hash cheaply and barely
            # compress); text members deflate.
            ctype = (
                zipfile.ZIP_STORED
                if m.role in ("corpus", "custody")
                else zipfile.ZIP_DEFLATED
            )
            zf.write(m.path, m.name, compress_type=ctype)
    return zip_path, envelope


def _store_bytes(path: Path) -> int:
    """Bytes a store occupies on disk: its main file plus its write-ahead log, if any.

    Stat only (R789): nothing here opens the store, its ``-wal`` or its ``-shm``. A file that is
    missing, or vanishes between the check and the stat (a checkpoint deleting the log), counts 0.
    """
    total = 0
    for p in (path, Path(str(path) + "-wal")):
        try:
            total += p.stat().st_size
        except OSError:
            continue
    return total


def write_backup_v2(
    dest: Path, passphrase: str | None = None, *, include_newsletters: bool = True
) -> dict:
    """Build a complete oo-backup-2 artifact at ``dest`` as ONE zip file (A-022).

    No product path calls it any more: the app's backups are the volume set
    (:func:`write_volume_backup`, run by ``src/backup/volume_job.py``). It stays for ``scripts/country_migration_evidence.py``
    and the tests, and every reader still accepts the single-file artifacts it wrote.

    ``passphrase`` set -> the ZIP is wrapped in the OOENC1 envelope and the
    signing keys ARE included; plaintext (no passphrase) -> keys are EXCLUDED
    and the manifest says so (D2). ``include_newsletters=False`` filters the
    corpus snapshot to drop imported-newsletter articles (maintainer 2026-06-21).
    Returns the manifest envelope.

    NOTE: the encrypted single-file path is one-shot AES-GCM (~2 GiB cap, whole
    archive in RAM) -- fine for small corpora + browser download. A corpus that
    exceeds the cap uses :func:`write_volume_backup` (server-side volume set).
    """
    include_keys = passphrase is not None
    # H3 disk-space preflight: refuse loudly before snapshotting if there is not enough room
    # for the staged snapshot + zip + encrypted output, instead of failing mid-write on a
    # full disk. Estimate from the live corpus DB (+ custody) size, times a peak-usage factor.
    from src.backup.sqlite_backup import live_db_path

    # Row 321: a WAL store keeps its recent commits in "<store>-wal" until a checkpoint, and the
    # snapshot copies them, so the log counts toward the room needed. Read by stat only, never by
    # opening the file (R789: closing a Python handle on a live store drops SQLite's locks).
    corpus_bytes = _store_bytes(live_db_path()) + _store_bytes(data_dir() / _CUSTODY_DB)
    preflight_free_space(
        dest.parent, corpus_bytes * _BUILD_SPACE_FACTOR, what="backup"
    )
    tmp_dir = dest.parent / f".bak-build-{secrets.token_hex(6)}"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    from src.backup.stream_backup import write_owner_marker

    write_owner_marker(tmp_dir)  # row 1497: a crash's leftover is offered for erasing only when it is known to be the app's
    try:
        zip_path, envelope = _build_backup_zip(
            tmp_dir, include_keys=include_keys, include_newsletters=include_newsletters
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        if passphrase is not None:
            from src.safety.crypto import encrypt_bytes

            blob = encrypt_bytes(zip_path.read_bytes(), passphrase)
            tmp_out = dest.with_name(dest.name + ".tmp")
            from src.backup.regular_file import replace_with

            replace_with(dest, blob, tmp=tmp_out)  # never through a link at either name in the destination (row 313)
        else:
            os.replace(zip_path, dest)
        return envelope
    finally:
        import shutil

        shutil.rmtree(tmp_dir, ignore_errors=True)


def write_volume_backup(
    dest_dir: Path,
    passphrase: str,
    *,
    include_newsletters: bool = True,
    volume_size: int | None = None,
    parity_fraction: float = 0.1,
    should_stop: Callable[[], bool] | None = None,
    progress_cb: Callable[[dict], None] | None = None,
    include_blobs: Iterable[str] | None = None,
    include_lanes: bool = False,
) -> dict:
    """Build the LARGE encrypted backup as a SET of <600 MB volumes + parity into the
    server-side directory ``dest_dir``.

    Since the P0.1 scale rework (2026-07-09) this delegates to the oo-volumes-2
    STREAMING engine (:mod:`src.backup.stream_backup`): members are sliced and
    encrypted DIRECTLY into volumes — no plaintext corpus snapshot (the corpus
    streams as its at-rest bytes inside one writer-gate window), no intermediate
    zip, bounded RAM end to end, INCREMENTAL (only changed volumes re-emit) and
    RESUMABLE (an interrupted run continues; a partial set can never be mistaken
    for a complete one — it has no final manifest). Always encrypted (a passphrase
    is required). ``should_stop``/``progress_cb`` drive the task-manager job.

    ``include_blobs`` (S6.2, default none): categories of large public files
    (``wiki_dumps``/``osm_regions``/``models``/``hf_models``) to carry INSIDE the
    artifact instead of alongside it. Opt-in — see
    :func:`src.backup.stream_backup.collect_blob_members` for the trade.
    Returns a measured summary dict."""
    from src.backup.stream_backup import write_stream_backup

    if not passphrase:
        raise ArtifactError("the volume backup is always encrypted: a passphrase is required")
    return write_stream_backup(
        Path(dest_dir),
        passphrase,
        include_newsletters=include_newsletters,
        volume_size=volume_size,
        parity_fraction=parity_fraction,
        should_stop=should_stop,
        progress_cb=progress_cb,
        include_blobs=include_blobs,
        include_lanes=include_lanes,
    )


def read_volume_backup(
    src_dir: Path,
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
    """Verify + (parity-)recover + reassemble a volume-set backup from the server-side
    directory ``src_dir``, then stage it like any oo-backup-2 artifact. Streams the
    reassembly to disk (never the whole archive in RAM, no 2 GiB cap). Raises loudly on
    unrecoverable corruption (named volumes) or a checksum/signature failure.

    Dispatches on the manifest kind: oo-volumes-2 (member-streamed, the current
    writer — an encrypted corpus member is converted with ``corpus_passphrase``,
    falling back to the live key then the backup passphrase) or the legacy
    oo-volumes-1 zip reassembly (read forever, D7)."""
    import shutil

    from src.backup.stream_backup import STREAM_KIND, read_stream_backup
    from src.backup.volumes import load_manifest, read_volume_set

    if load_manifest(src_dir).get("kind") == STREAM_KIND:
        return read_stream_backup(
            src_dir,
            passphrase,
            staging_root,
            corpus_passphrase=corpus_passphrase,
            include_merge_budget=include_merge_budget,
            should_stop=should_stop,
            reserve_bytes=reserve_bytes,
            reserve_what=reserve_what,
            repair=repair,
        )
    if reserve_bytes:
        # Row 422 P1 stages only oo-volumes-2 sets under another item's merge: this legacy path has no preflight to
        # count a reservation in, so it is refused rather than run without one.
        raise ArtifactError("an oo-volumes-1 set is not staged ahead of another import")

    import time

    from src.backup.stream_backup import make_restore_staging

    staging = make_restore_staging(staging_root or data_dir())  # R829 (B): private, 0700, a new name
    temp_zip = staging / "_reassembled.zip"
    stage_a_timings: dict[str, float] = {}
    # This staging holds decrypted volumes and then the plaintext corpus: marked as a live job's while this runs, and
    # carrying its owner's marker, so a crash's leftover is removed at the next start rather than a day later (R686).
    from src.backup.stream_backup import (
        register_active_staging,
        unregister_active_staging,
        write_owner_marker,
    )

    register_active_staging(staging)
    try:
        write_owner_marker(staging)
        t0 = time.monotonic()
        # ``should_stop`` (ruling item 15): reassembly is one of an import's longest
        # phases, so a Stop must reach it. An abort raises VolumeStopped; the except
        # below removes the whole disposable staging dir, so nothing partial survives.
        read_volume_set(
            src_dir, passphrase, temp_zip, should_stop=should_stop
        )  # verify + parity recover + checksum
        stage_a_timings["verify_recover_reassemble"] = round(time.monotonic() - t0, 3)
        with open(temp_zip, "rb") as fh:
            if fh.read(4) != _ZIP_MAGIC:
                raise ArtifactError("reassembled archive is not an oo-backup-2 zip")
        t1 = time.monotonic()
        with zipfile.ZipFile(temp_zip) as zf:
            names = set(zf.namelist())
            if "manifest.json" not in names or "corpus.db" not in names:
                raise ArtifactError("zip is not an oo-backup-2 artifact (missing manifest/corpus)")
            _safe_extract(zf, staging)
        temp_zip.unlink(missing_ok=True)
        staged = _finalize_staged(staging, was_encrypted=True)
        stage_a_timings["extract_and_verify"] = round(time.monotonic() - t1, 3)
        seal_staged_members(staged, stage_a_timings)
        staged.stage_a_timings = stage_a_timings
        give_key_passphrases(staged, corpus_passphrase, passphrase)
        return staged
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        from src.backup.staged_key import forget_under

        forget_under(staging)  # its keys go with the folder (R829 A)
        raise
    finally:
        unregister_active_staging(staging)


# --------------------------------------------------------------------------- #
#  Read / stage
# --------------------------------------------------------------------------- #
_EXTRACT_CHUNK = 1024 * 1024
#: What one member, and one directory level of its path, cost on disk beyond their bytes (a block and an inode, rounded up).
_ENTRY_OVERHEAD = 4096
#: Far beyond any backup the app writes (a few files, plus the public files an artifact may carry), far below what fills a disk.
_MAX_MEMBERS = 200_000
_MAX_DEPTH = 64


def _safe_extract(zf: zipfile.ZipFile, staging: Path) -> None:
    """Extract with zip-slip protection and a bound on what is written (audit recheck P3).

    Every member must resolve inside staging. The free-space preflight before staging can only
    see the archive, and a zip's members may inflate far beyond it (a 204 KB zip was measured
    inflating to 200 MiB), so the sum of the DECLARED sizes is preflighted here, before a byte is
    written; and since a declared size can lie, each member is then copied by hand and refused
    the moment it yields more than it declared. Bytes are not all a member costs: each one, and each
    directory level of its path, also takes a block and an inode, so a few hundred empty members
    nested hundreds of levels deep wrote 705 MiB from a 737 KB zip whose declared sum was 203 bytes.
    So each member and each level of its path is charged ``_ENTRY_OVERHEAD`` too, and the member
    count and path depth are capped. Together these keep a crafted or damaged backup from filling
    the data disk the live store writes to."""
    from src.backup.windows_names import name_unsafe_here

    root = staging.resolve()
    infos = zf.infolist()
    if len(infos) > _MAX_MEMBERS:
        raise ArtifactError(sentence.said(
            "artifact has {infos} members, more than any backup carries ({MAX_MEMBERS})",
            infos=sentence.judged(len(infos)),
            MAX_MEMBERS=sentence.judged(_MAX_MEMBERS),
        ))
    targets: list[tuple[zipfile.ZipInfo, Path]] = []
    needed = 0
    for info in infos:
        name = info.filename
        parts = Path(name).parts
        if len(parts) > _MAX_DEPTH:
            raise ArtifactError(sentence.said(
                "member path in artifact is {parts} levels deep, more than any backup carries",
                parts=sentence.judged(len(parts)),
            ))
        needed += max(0, info.file_size) + _ENTRY_OVERHEAD * len(parts)
        if Path(name).is_absolute() or ".." in parts or name_unsafe_here(name):
            # row 601: on Windows a ":" in ANY segment ("a/b:stream") writes an alternate data stream, a device name opens the
            # device, a trailing dot or space lands on another name; resolve() and the containment check below see none of it
            raise ArtifactError(sentence.said("unsafe member path in artifact: {name!r}", name=name))
        target = (staging / name).resolve()
        # Containment must be checked with ``is_relative_to``, never a string prefix
        # (see folder_backup.py's place_artifact_file_members docstring for the same
        # rule) -- a sibling directory (e.g. ``staging-12`` vs ``staging-1``) shares a
        # string prefix without being contained.
        if not target.is_relative_to(root):
            raise ArtifactError(sentence.said("unsafe member path in artifact: {name!r}", name=name))
        targets.append((info, target))
    preflight_free_space(staging, needed, what="restore", suggest_volume=False)
    from src.backup.stream_backup import STAGING_FILE_MODE, private_mkdirs

    for info, target in targets:
        # R829 (B): every folder and file of an extracted restore is owner-only, like the staging folder that holds it.
        if info.is_dir():
            private_mkdirs(target)
            continue
        private_mkdirs(target.parent)
        left = info.file_size
        with zf.open(info) as src, create_new(target, mode=STAGING_FILE_MODE) as dst:
            while True:
                chunk = src.read(min(_EXTRACT_CHUNK, left + 1))
                if not chunk:
                    break
                if len(chunk) > left:
                    raise ArtifactError(sentence.said(
                        "member {info_filename!r} is larger than the size it declares",
                        info_filename=info.filename,
                    ))
                left -= len(chunk)
                dst.write(chunk)


def read_artifact(
    blob: bytes, passphrase: str | None = None, staging_root: Path | None = None
) -> StagedArtifact:
    """Detect, decrypt (if needed), unpack and VERIFY an uploaded artifact.

    Accepts, forever (D7): oo-backup-2 zips (plain or OOENC1-wrapped), legacy
    bare SQLite backups, and legacy v1 .ooenc files (OOENC1 around a bare DB).
    Returns a StagedArtifact; raises ArtifactError/EncryptionError on anything
    that cannot be staged safely. Nothing outside the staging dir is touched.
    """
    import shutil
    import time

    if not blob:
        raise ArtifactError("empty upload")

    # Stage-A timing (field-feedback Session A §4, "instrument first"): two
    # sub-steps with meaningfully different cost profiles -- "decrypt" (the
    # OOENC1 unwrap, ~0 when the upload wasn't encrypted -- recorded either
    # way, honestly near-zero rather than omitted) and "extract_and_verify"
    # (disk preflight + zip extraction + manifest signature/hash checks).
    stage_a_timings: dict[str, float] = {}
    t0 = time.monotonic()
    was_encrypted = blob[:8] == b"OOENC1\x00\x00"
    if was_encrypted:
        if passphrase is None:
            raise ArtifactError("this artifact is encrypted: a passphrase is required")
        from src.safety.crypto import decrypt_bytes

        blob = decrypt_bytes(blob, passphrase)  # loud on wrong passphrase/tamper
    stage_a_timings["decrypt"] = round(time.monotonic() - t0, 3)

    # H3 disk-space preflight: the members are extracted to the staging filesystem; the
    # corpus DB (the bulk) is stored uncompressed in the zip, so the extracted size is at
    # least the (decrypted) blob size. Refuse loudly before staging on a full disk. This is
    # only a floor: _safe_extract preflights the members' declared sizes and bounds each one.
    root = staging_root or data_dir()
    preflight_free_space(root, len(blob), what="restore", suggest_volume=False)

    from src.backup.stream_backup import make_restore_staging

    staging = make_restore_staging(root)  # R829 (B): private, 0700, a new name

    # Anything below this point that raises (a malformed zip, a missing member, a
    # signature/hash mismatch in _finalize_staged...) must not leave the extracted
    # -- potentially plaintext -- corpus copy behind on disk indefinitely. Sibling
    # restore paths (read_volume_backup, read_stream_backup) already clean up on
    # failure; this path did not (audit finding 2026-07-17).
    t1 = time.monotonic()
    try:
        if blob[:16] == _SQLITE_MAGIC:
            corpus = staging / "corpus.db"
            from src.backup.stream_backup import STAGING_FILE_MODE

            with create_new(corpus, mode=STAGING_FILE_MODE) as fh:  # owner read and write only (R829 B)
                fh.write(blob)
            stage_a_timings["extract_and_verify"] = round(time.monotonic() - t1, 3)
            bare = StagedArtifact(
                kind="legacy-ooenc" if was_encrypted else "legacy-db",
                staging_dir=staging,
                corpus_path=corpus,
                custody_path=None,
                manifest=None,
                signature_state="unsigned",
                origin_fingerprint="unsigned",
                members=[{"name": "corpus.db", "role": "corpus"}],
                encrypted=was_encrypted,
                stage_a_timings=stage_a_timings,
            )
            seal_staged_members(bare, stage_a_timings)
            return bare

        if blob[:4] != _ZIP_MAGIC:
            raise ArtifactError("not an Open Omniscience backup (unknown format)")

        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            names = set(zf.namelist())
            if "manifest.json" not in names or "corpus.db" not in names:
                raise ArtifactError("zip is not an oo-backup-2 artifact (missing manifest/corpus)")
            _safe_extract(zf, staging)
        staged = _finalize_staged(staging, was_encrypted)
        stage_a_timings["extract_and_verify"] = round(time.monotonic() - t1, 3)
        seal_staged_members(staged, stage_a_timings)
        staged.stage_a_timings = stage_a_timings
        give_key_passphrases(staged, None, passphrase if was_encrypted else None)
        return staged
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        from src.backup.staged_key import forget_under

        forget_under(staging)  # its keys go with the folder (R829 A)
        raise


#: The ceiling on a staged ``manifest.json`` (row 369): the volume manifest's own (``src.backup.volumes``), since the
#: two list the same members and a backup this build wrote never comes near it.
STAGED_MANIFEST_MAX_BYTES = 256 * 1024 * 1024


def _read_staged_manifest(staging: Path) -> dict:
    """The staged ``manifest.json`` as a JSON object, read the way every other manifest is (row 369): a regular file
    only (a link, a pipe or a device is never opened for a read, and the open never blocks), at most
    :data:`STAGED_MANIFEST_MAX_BYTES` long. Anything else is refused as unreadable, never read to its end."""
    from src.backup.manifest_file import read_manifest_json
    from src.utils.unique_json import REPEATED_FIELD, RepeatedFieldError, gives_a_field_twice

    try:
        envelope = read_manifest_json(staging / "manifest.json", max_bytes=STAGED_MANIFEST_MAX_BYTES, name_repeated=True)
        if gives_a_field_twice(envelope):  # only its ``manifest`` is signed
            raise RepeatedFieldError
    except RepeatedFieldError:  # row 1489
        raise ArtifactError(sentence.said("the backup's manifest is refused: {why}", why=sentence.judged(REPEATED_FIELD))) from None
    if not isinstance(envelope, dict):
        raise ArtifactError(
            sentence.said(
                "the backup's manifest could not be read (missing, not a regular file, larger than "
                "{STAGED_MANIFEST_MAX_BYTES} bytes, or not a JSON object)",
                STAGED_MANIFEST_MAX_BYTES=sentence.judged(STAGED_MANIFEST_MAX_BYTES),
            )
        )
    return envelope


def _staged_member_problem(path: Path, entry: dict) -> str | None:
    """Why the staged member at ``path`` is not the one ``entry`` lists, or None when it is (row 369).

    Read the way the backup checks read a listed file (rows 336, 342): a regular file only, and never more than one
    byte past the size the manifest lists, so a member that is a link, a pipe or a device is named unreadable without a
    read, and one larger than listed (or growing while it is read) is a mismatch without being hashed to its end. An
    entry from a build that listed no whole-number size is still hashed, regular files only."""
    from src.backup.bounded_hash import LongerThanListed, sha256_read
    from src.backup.regular_file import NotARegularFile, open_regular

    listed = entry.get("bytes")
    max_bytes = listed if isinstance(listed, int) and not isinstance(listed, bool) and listed >= 0 else None
    try:
        with open_regular(path) as f:
            digest = sha256_read(f, max_bytes)
    except NotARegularFile:
        return "unreadable: not a regular file (a link, a pipe or a device is never read)"
    except LongerThanListed:
        return "larger than its listed size (corrupted or altered)"
    except OSError as exc:
        return f"unreadable ({type(exc).__name__})"
    if digest != entry.get("sha256"):
        return "sha256 mismatch (corrupted or altered)"
    return None


def _finalize_staged(
    staging: Path,
    was_encrypted: bool,
    *,
    verified_absent: frozenset[str] = frozenset(),
    reassembled: dict[str, tuple[str, int]] | None = None,
    segments_allowed: bool = False,
) -> StagedArtifact:
    """Validate the manifest, verify its signature + member hashes, and build the
    StagedArtifact for an ALREADY-EXTRACTED oo-backup-2 staging dir. Shared by the
    in-memory upload path (read_artifact) and the volume-set paths (read_volume_backup).

    ``verified_absent`` names members whose bytes the STREAMING reassembly already
    checksum-verified and then removed or converted (an encrypted corpus/custody
    member becomes the plaintext copy the merge reads; keeping both would double
    the staging disk at corpus scale) — they are exempt from the missing/hash
    check here, having passed the equivalent check upstream.

    ``reassembled`` (the volume path) names every member the streamed reassembly hashed, with the digest and size it
    found; the reassembly read an UNSIGNED index, so its word is held to the signed manifest here. Given, a
    ``verified_absent`` member is exempt only when it was reassembled with the signed digest and size (a member the
    index dropped or lost is never exempt), and a corpus segment member (R873) is not hashed a second time only when
    the signed manifest lists it as a segment with that very digest and size. ``segments_allowed``: only a volume backup carries segment members;
    any other artifact that lists one is refused, so a segment member is never left unchecked or unfolded."""
    envelope = _read_staged_manifest(staging)
    manifest = envelope.get("manifest") or {}
    schema = manifest.get("backup_schema")
    if schema not in ACCEPTED_BACKUP_SCHEMAS:
        raise ArtifactError(
            sentence.said(
                "unsupported backup schema {schema!r} (this build reads {ACCEPTED_BACKUP_SCHEMAS})",
                schema=schema,
                ACCEPTED_BACKUP_SCHEMAS=sentence.judged(", ".join(ACCEPTED_BACKUP_SCHEMAS)),
            )
        )

    # Verify the manifest signature with the EMBEDDED key: this proves the manifest is
    # unchanged since that key signed it, and records which key that was. It proves
    # nothing about where the file came from (the key travels inside it), and it does
    # NOT make the content trusted (R800).
    signature_state = "unsigned"
    fingerprint = "unsigned"
    if envelope.get("signature") and envelope.get("public_key"):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        from src.reporting.evidence import canonical_bytes

        try:
            pub = Ed25519PublicKey.from_public_bytes(bytes.fromhex(envelope["public_key"]))
            pub.verify(bytes.fromhex(envelope["signature"]), canonical_bytes(manifest))
            signature_state = "verified"
            fingerprint = envelope["public_key"]
        except (InvalidSignature, ValueError):
            signature_state = "bad-signature"

    if not segments_allowed and (
        "segments" in manifest or any(isinstance(m, dict) and m.get("role") == "corpus-segment" for m in manifest.get("members", []))
    ):
        raise ArtifactError("corpus segment members are only read from a volume backup; this artifact lists them")
    from src.backup.segment_members import is_segment_member

    checked = reassembled or {}
    hash_failures: list[str] = []
    segment_problems: dict[str, str] = {}
    for m in manifest.get("members", []):
        found = checked.get(m["name"])
        agrees = found is not None and found[0] == m.get("sha256") and found[1] == m.get("bytes")
        if m["name"] in verified_absent:
            if reassembled is None or agrees:
                continue  # checksum-verified during streamed reassembly, then converted
            hash_failures.append(
                sentence.said("{name}: not reassembled as the signed manifest lists it", name=m["name"])
            )
            continue
        if agrees and is_segment_member(m):
            continue  # R873: hashed during the streamed reassembly, and the signed entry agrees
        p = member_path(staging, m["name"])
        if p is None:
            hash_failures.append(sentence.said("{name}: unsafe member name", name=m["name"]))
            continue
        missing = not os.path.lexists(p)  # a link is never followed to decide this: a dangling one is "not a regular file"
        problem = "missing from archive" if missing else _staged_member_problem(p, m)
        if problem is None:
            continue
        if is_segment_member(m):
            # R873: not a critical member. The signed manifest's role decides, never the volume index's: a corpus member
            # relabelled there is still the corpus here. The file goes, so nothing reads a member that failed its check.
            segment_problems[str(m["name"])] = "damaged"
            if not missing:
                with contextlib.suppress(OSError):
                    p.unlink()
            continue
        hash_failures.append(sentence.said("{name}: {problem}", name=m["name"], problem=sentence.judged(problem)))

    custody = staging / _CUSTODY_DB
    return StagedArtifact(
        # The schema the artifact ACTUALLY carries, never the one this build
        # writes. It reaches `merge_batches.artifact_kind`, i.e. the operator's
        # own record of what they restored; stamping every restore with the
        # current literal would make an `oo-backup-2` restore read as an
        # `oo-backup-3` one, and no later reader could tell them apart.
        kind=schema,
        staging_dir=staging,
        corpus_path=staging / "corpus.db",
        custody_path=custody if custody.exists() else None,
        manifest=manifest,
        signature_state=signature_state,
        origin_fingerprint=fingerprint,
        members=manifest.get("members", []),
        hash_failures=hash_failures,
        encrypted=was_encrypted,
        segment_problems=segment_problems,
    )


def seal_staged_members(staged: StagedArtifact, stage_a_timings: dict[str, float] | None = None) -> None:
    """R829 A2: nothing a backup brings stays on disk in plaintext for the import's duration. Called by every reader
    once its staged artifact is built and verified: a corpus or custody log the reassembly already opened with its own
    key (A1) is left as it is, and a plaintext one is sealed now, after its bytes passed their checks, under a random
    key held only in this process. A refused artifact (a hash failure) is removed unsealed a moment later. Timed as its
    own ``stage_a:seal``."""
    import time

    if staged.hash_failures:
        return
    from src.backup import staged_key
    from src.monitoring.secret_scrub import record_text

    t0 = time.monotonic()
    try:
        _seal_staged(staged.corpus_path)
        _disarm_staged(staged.corpus_path)
    except staged_key.StagedKeyError as exc:
        raise ArtifactError(record_text(exc)) from None  # fixed words of its own, scrubbed as every record is
    if staged.custody_path is not None:
        try:
            _seal_staged(staged.custody_path)
            _disarm_staged(staged.custody_path)
        except staged_key.StagedSchemaRefused:
            # Row 432: the custody log is refused and left out, the import goes on, in the words the merge uses when it
            # refuses one itself (merge_custody, row 1196: words that name the custody log); a damaged or unsealable one
            # still stops the import, as before.
            staged.custody_refused = staged_key.CUSTODY_REFUSED
            staged.custody_path.unlink(missing_ok=True)
            staged_key.forget(staged.custody_path)
            staged.custody_path = None
        except staged_key.StagedKeyError as exc:
            raise ArtifactError(record_text(exc)) from None
    if stage_a_timings is not None:
        stage_a_timings["seal"] = round(time.monotonic() - t0, 3)


def _seal_staged(path: Path) -> None:
    """Seal one staged plaintext SQLite file (R829 A2); a file the import already keyed, or that is not there, is left."""
    from src.backup import staged_key
    from src.database.connect import is_encrypted_file

    if staged_key.is_keyed(path) or not path.is_file() or path.is_symlink():
        return
    if is_encrypted_file(path) is not False:
        return  # not a plaintext SQLite file: the validation names what it is
    try:
        staged_key.seal_plaintext(path)
    except staged_key.NotADatabase:
        return  # nothing a database holds is in it; the validation refuses it in its own words


def _disarm_staged(path: Path) -> None:
    """Drop every trigger and view the backup's copy carries (row 432, :func:`staged_key.disarm_staged`), once it is
    staged and before anything writes to it. A file that is not a keyed copy or a plaintext SQLite file is left: the
    validation refuses it in its own words."""
    from src.backup import staged_key
    from src.database.connect import is_encrypted_file

    if not path.is_file() or path.is_symlink():
        return
    if not staged_key.is_keyed(path) and is_encrypted_file(path) is not False:
        return
    try:
        staged_key.disarm_staged(path)
    except staged_key.NotADatabase:
        return  # it does not read as a database: the validation refuses it in its own words, before any merge
    # Anything else (a drop that failed part-way, a refused schema) propagates as a StagedKeyError: never "nothing to drop".


def cleanup_staging(staged: StagedArtifact) -> None:
    """Remove a staging directory (after merge, or on any failure path), and forget the keys of its staged copies."""
    import shutil

    from src.backup.staged_key import forget_under

    shutil.rmtree(staged.staging_dir, ignore_errors=True)
    forget_under(staged.staging_dir)


def cleanup_stale_staging(max_age_hours: float = 24.0) -> int:
    """Boot-time janitor: remove orphaned backup/restore temps in the data dir —
    ``.restore-*``, ``.bak-build-*`` and the backup route's ``.oo-backup-*`` staging dirs plus ``*.oopart`` /
    ``*.reassembling`` files older than ``max_age_hours`` (a ``.bak-build-*`` or ``.oo-backup-*`` dir whose owner marker names a dead
    process goes at once). A crashed backup must
    not leak gigabytes silently (2026-07-09 field event: ~120 GB of unidentified
    data-dir growth, prime suspect = orphaned staging — which for the OLD format
    contained a PLAINTEXT corpus snapshot, an at-rest-encryption violation on top).
    Age-guarded and registry-guarded: a LIVE job's staging is never touched
    (src.backup.stream_backup.active_staging). Returns count removed (the data dir's own).

    A backup that had to copy the corpus first makes that copy in a staging dir on the DESTINATION
    drive, so a crash leaves it there, where this janitor never looked: the destinations that were
    ever given a copy are remembered in the data dir and swept too (a dead owner's dir at once, an
    unmounted drive skipped and kept), on a thread of their own because asking a stale network
    mount whether it exists can block for minutes."""
    from src.backup.stream_backup import (
        sweep_remembered_destinations_in_background,
        sweep_stale_backup_temps,
    )

    removed = sweep_stale_backup_temps(data_dir(), max_age_hours=max_age_hours)
    sweep_remembered_destinations_in_background()
    return removed
