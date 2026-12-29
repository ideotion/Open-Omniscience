"""Is the data folder the app's own, or a folder it shares with other files? (R711)

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The emergency erase ends by removing the whole data folder, and the secure uninstall does the same. That is right for a
folder the app chose itself: the default location, or the ``OOS data`` folder the first-launch step creates. It is wrong for
a folder an operator pointed ``OO_DATA_DIR`` at by hand that holds their own files too: their home folder, a drive root, a
mount point, a projects folder. There the erase must still destroy everything the app owns, and must not touch the rest.

So this module answers, by NAME only (nothing is opened or read):

* :func:`folder_scope` -- is this folder shared, and why (a ``reason`` code the UI translates). OWNERSHIP IS DECIDED BY WHERE
  THE APP PUT THE FOLDER, never by the app's own files in it: the app writes ``session_state.json`` at every start, so "holds
  a file of ours" is true of any folder the app has ever started in and protected nothing (the security read's finding).
* :func:`is_app_owned` -- is this top-level entry one the app writes (a known name, a database's side file, a copy or
  staging pattern, an atomic-write temp or a lock beside one of those).
* :func:`owned_spec` -- the same rules as plain lists for the uninstall watcher, which cannot import the app. In a shared
  folder it leaves out the app's COMMON names (``models``, ``cache``, ``keys``...): an operator's own folder can carry one of
  them, so an erase there leaves it and names it rather than destroy what may be theirs.

The name list is kept complete by ``tests/test_data_scope.py``, which reads every name the code joins onto ``data_dir()``
(directly, through a module constant, or through a helper that takes the name) and fails on one this module does not know.
"""

from __future__ import annotations

import contextlib
import functools
import os
import re
import stat
from pathlib import Path
from typing import NamedTuple

#: Top-level FILES the app writes into its data folder.
APP_FILES: frozenset[str] = frozenset({
    "open_omniscience.db", "custody_log.db", "anchors.db",
    "analytics.duckdb", "analytics.duckdb.kdf", "analytics.duckdb.wal", ".oo_columnar_probe.duckdb",
    "activity_ledger.jsonl", "app_errors.jsonl", "app_settings.json", "archive_backfill.json", "at_rest_encryption.json",
    "article-indexes-attempt.json", "backup-temp-dests.json", "bench-anchors.json", "bench_progress_state.json",
    "briefing_cache.json", "briefing_dismiss_reasons.json", "briefing_dismissed.json", "briefing_draft.json",
    "collect_capacity.json", "collect_perf.jsonl", "criteria_calibration_cursor.json", "custody_pending.jsonl",
    "custody_pending.unreadable", "custody_settings.json", "database-damage.json", "database-repair-attempt.json",
    "expedition.json", "feed_preflight.jsonl", "field_test.jsonl", "frozen-batch.json", "hazards_snapshot.json",
    "host_schedule.json", "import_queue.json", "import_results.jsonl", "incremental_vacuum.json",
    "integrity_collapse.json", "keyword-coverage.json", "keyword_cleanup.json", "keyword_filter.json",
    "keyword_fold_job.json", "keyword_fold_report.json", "keyword_rings_local.yml", "langdetect_state.json",
    "legal_consent.json", "live_stats_days.json", "memory_stop.json", "narration_progress_state.json", "native_inflight.bin",
    "newsletter_import.json", "ollama_install_interrupted", "oo-export-request.json", "oo-folder-backup.json", "pass_journal.jsonl",
    "perception_extract_progress_state.json", "quarantine_job.json", "reindex_backlog.json", "reindex_job.json",
    "robots_cache.json", "rollup_build.json", "rollup_stopped.json", "runs.jsonl", "safety_settings.json",
    "scheduler_runs.jsonl", "scheduler_settings.json", "search_reindex_job.json", "search_reindex_report.json",
    "search_timing.jsonl", "search_timing_browse.jsonl", "session_history.jsonl", "session_hwm.json",
    "session_liveness.json", "session_pressure.json", "session_pressure_light.json", "session_state.json",
    "source_enrich.json", "source_preflight.jsonl", "source_tags_progress_state.json", "stoplist_recompute.json",
    "storage_events.json", "translation-sweep-coverage.json", "triage_progress_state.json", "update-plan.json",
    "update-result.json", "update-server.pid", "update.lock", "vitals_history.json", "vllm_start_attempts.jsonl", "volumes.json",
    "volumes.building.json", "volumes-readme.json", "weather_signals.json", "world_discovery.json",
    "calendar_autoimport.json", "calendar_feed_attempts.json", "calendar_feed_checks.json", "calendar_feed_imports.json",
    "calendar_feeds.yml", ".oos-volume",
    # the Field data instance tag (src/paths.INSTANCE_ID_FILE) and the card self-check beside the briefing cache (2026-11-14)
    ".oo-instance-id", "card_quality_selfcheck.jsonl",
    # R729: which backups still owe this machine a living-source merge (src/backup/lane_merge.py)
    "lane_merge_pending.json",
    # R827 R7(a): an import activation whose whole-file check is still owed (src/backup/merge.py)
    "import-unverified-activation.json",
    # R833 (row 426): which safety copies an import made and whether it reached its swap (src/backup/own_net.py)
    "import-safety-copies.json",
    # Row 1021 (R1062): a request to encrypt the library at the next start, {"v":1} only (src/database/encrypt_at_start.py)
    "encrypt-at-next-start.json",
    # Row 619 (R907): the lock file one restore at a time holds open in src/backup (its existence means nothing)
    "restore.lock",
})

#: Top-level FOLDERS the app writes into its data folder.
APP_DIRS: frozenset[str] = frozenset({
    "annotations", "bench", "bulletin", "cache", "diagnostics", "duckdb_tmp", "import_reports", "ip_geo", "keys",
    "leases", "models", "osm_borders", "osm_regions", "osm_work", "rings", "run_logs", "runtime", "thesauri", "triage",
    "vllm_failed_starts", "vllm_venv", "weather_context", "wiki_dumps", ".oo_scrub",
})

#: The app's names an operator's own entry can also carry. In a SHARED folder these are left and named in the report, never
#: destroyed: the erase cannot tell the app's ``models`` folder from the operator's. (In a folder of the app's own, they go.)
#: Only names whose app contents are re-downloadable or carry nothing about the corpus (model weights, compute caches,
#: process leases, the runtime folder): the app's ``annotations`` (the operator's notes), ``triage`` (AI-run logs about corpus
#: items), ``bench``, ``bulletin`` and ``diagnostics`` hold what the erase exists to destroy, so they always go; ``keys`` keeps
#: the operator's files but loses every key of the app's (crypto_erase.py).
COMMON_NAMES: frozenset[str] = frozenset({"cache", "keys", "leases", "models", "runtime"})

#: R806 (2): the exact names the app writes INSIDE its ``keys`` folder, and nothing else. ``keys`` is the app's by its CONTENT, never by
#: its name: a real folder (not a link) holding only these. Each is listed where the app writes it:
#: the custody signer, src/custody/signing.py:432-433; the annotation signer, src/annotations/bundle.py:125-126; the evidence key,
#: src/reporting/evidence.py:47; the restore places exactly these less the marker, src/backup/merge.py (_APP_KEY_FILES, derived from this set, R808);
#: the restore marker beside each signer's Ed25519 key (R801/R816), src/reporting/evidence.py restored_key_marker; the private-copy folder, src/custody/keyfile.py:108.
APP_KEY_NAMES: frozenset[str] = frozenset({
    *(f"{who}{form}" for who in ("custody", "annotations") for form in ("_ed25519.pem", "_ml_dsa_65.key")),
    # the evidence signer has an Ed25519 key only: no version of the app ever wrote an evidence_ml_dsa_65.key (git log -S
    # over every ref, 2026-11-24), so that name is not the app's and neither an erase nor a restore treats it as such (row 385)
    "evidence_ed25519.pem",
    # R801 / R816: the restored-key marker the app writes beside each Ed25519 key a restore places (src/reporting/evidence.py
    # restored_key_marker; written by src/backup/merge.py _restore_key_files)
    *(f"{who}_ed25519.pem.restored-from-backup" for who in ("custody", "annotations", "evidence")),
})
#: The private-copy folder inside ``keys`` (src/custody/keyfile.py:108), and the one name the app gives a file in it:
#: ``<key file>.<pid>.<thread>.<token>.<kind>`` (src/custody/keyfile.py:111-128, private_name), where ``<key file>`` is one of the
#: EXACT names above (R807 (3): never a suffix or a looser shape) and ``<kind>`` is ``new`` or ``rewrap``, the only two the app
#: passes (src/custody/keyfile.py:316 and :370).
KEYS_PENDING = ".pending"
KEYS_PENDING_RE = (
    "(?:" + "|".join(re.escape(n) for n in sorted(APP_KEY_NAMES)) + r")\.[0-9]+\.[0-9]+\.[0-9a-f]{12}\.(?:new|rewrap)"  # ASCII digits only: \d takes any script's
)


def keys_folder_state(keys_dir: Path, *, ignore=None) -> str:
    """R806 (2): ``absent``, ``app`` (a real folder holding only :data:`APP_KEY_NAMES` and a real ``.pending`` folder holding
    only private copies), ``foreign`` (anything else: a link, a junction, a file, an entry the app does not write) or
    ``unlisted`` (it, or its ``.pending``, could not be listed: R798, "could not check"). Never follows a link; never raises. ``ignore``: a test of an entry's path that is passed over (the installer
    scripts' question only, src/safety/script_uninstall_data.py)."""
    import stat as _stat

    def kind(p: Path) -> str:
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unlisted"
        if _stat.S_ISLNK(st.st_mode):
            return "link"
        if _stat.S_ISDIR(st.st_mode):
            try:
                return "link" if os.path.isjunction(p) else "dir"
            except (OSError, AttributeError):
                return "link"
        return "file" if _stat.S_ISREG(st.st_mode) else "other"

    try:
        k = kind(keys_dir)
        if k in ("absent", "unlisted"):
            return k
        if k != "dir":
            return "foreign"
        try:
            names = os.listdir(keys_dir)
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "unlisted"
        for name in names:
            if ignore is not None and ignore(keys_dir / name):
                continue
            if name == KEYS_PENDING:
                if kind(keys_dir / name) != "dir":
                    return "foreign"
                try:
                    inner = os.listdir(keys_dir / name)
                except OSError:
                    return "unlisted"
                for n in inner:
                    if not re.fullmatch(KEYS_PENDING_RE, n) or kind(keys_dir / name / n) != "file":
                        return "foreign"
            elif name not in APP_KEY_NAMES or kind(keys_dir / name) != "file":
                return "foreign"
        return "app"
    except Exception:  # noqa: BLE001 - a question that fails is answered "could not check", never "the app's"
        return "unlisted"


#: Row 378 (R836, R837 amends Q1): folders the app owns by the SHAPE of each first-level entry, never by the folder's name alone.
#: An erase (both scopes) and the uninstall watcher remove only the first-level entries that fit one of these shapes; anything
#: else, a link, or an entry that is not a plain file or folder, is left and counted (never followed, never matched by shape:
#: R783/R791), the folder stays, and so does the data folder (as R806 keeps ``keys``). Each shape is a full match on the name,
#: ``kind`` is what the entry must be (``file`` or ``dir``, by ``lstat``), and ``second`` (a folder only) lists the ONLY names its
#: own first level may hold, each a real folder (``dirs``) or a regular file (``files``): anything else there leaves the whole entry.
#: ``own`` is a shape that is the app's only in a folder of the app's own: a bare generic name an operator's folder can carry too
#: (R837: "generic cache names stay owned by name in the app's own folder and are left and counted in a shared folder").
#: Every shape also takes the app's two temp endings (``file_lock.temp_name``'s ``.tmp.<pid>.<thread>``, the folder backup's
#: ``.oopart``, and its per-copy ``.<8 hex>.oopart``). Each shape is cited where the app writes it; the PR for row 378 lists each
#: one and which side it fell on.
#: R837 (and the coordinator's word on "xet"): the ONLY names the app's Hugging Face home may hold at its first level, an explicit
#: list, never a pattern: the hub cache, Hugging Face's xet cache, and its two sign-in token files (credentials: the erase destroys
#: them in its early pass with the other secrets, crypto_erase.py step 2b).
HF_HOME_DIRS: tuple[str, ...] = ("hub", "xet")
HF_TOKEN_FILES: tuple[str, ...] = ("token", "stored_tokens")
_TEMP_ENDING = r"(?:\.tmp\.[0-9]+\.[0-9]+|(?:\.[0-9a-f]{8})?\.oopart)?"
SHAPED_DIRS: dict[str, tuple[dict, ...]] = {
    # src/llm/model_store.py:90-112: Ollama's store and Hugging Face's home. Below them are third-party trees, judged at their own
    # first level (R837): Ollama writes only blobs, manifests and (newer versions) manifests-v2 there; HF_HOME holds hub, HF's xet cache and its token files.
    "models": (
        {"re": "ollama", "kind": "dir", "second": {"dirs": ("blobs", "manifests", "manifests-v2"), "files": ()}},
        {"re": "huggingface", "kind": "dir", "second": {"dirs": HF_HOME_DIRS, "files": HF_TOKEN_FILES}},
    ),
    # src/llm/vllm_lifecycle.py:2262-2268 (XDG_CACHE_HOME is the folder itself, so Hugging Face's default home lands here too):
    # "vllm-config" is the app's by its shape; the bare names only in a folder of the app's own (R837).
    "cache": (
        {"re": "vllm-config", "kind": "dir"},
        *({"re": n, "kind": "dir", "own": True} for n in ("triton", "inductor", "nv", "vllm", "huggingface")),
    ),
    # src/llm/installer.py:318-333: the installer's staged script, a 16-hex token in its name
    "runtime": ({"re": r"ollama-install-[0-9a-f]{16}\.sh", "kind": "file"},),
    # src/*/corpus_lease.py:74-117: <lease name>.<uuid4 hex>.lease
    "leases": (
        {"re": r"[a-z]+(?:-[a-z]+)*\.[0-9a-f]{32}\.lease", "kind": "file"},
        # src/database/segment_write.py _write_claim: a live bulk load's claim, segment-load.<uuid4 hex>.claim (R826 stage 4a)
        {"re": r"segment-load\.[0-9a-f]{32}\.claim", "kind": "file"},
    ),
    # src/wiki/dumps.py:115-136, :214, :293 and src/wiki/dump_index.py:43
    "wiki_dumps": (
        {"re": r"downloads\.json(?:\.tmp)?", "kind": "file"},
        {"re": r"(?=[a-z0-9-]{1,32}wiki-)[a-z0-9]+(?:-[a-z0-9]+)*wiki-latest-pages-articles(?:-multistream(?:-index)?)?"
               r"\.(?:xml|txt)\.bz2", "kind": "file"},
        {"re": r"dump_index\.sqlite(?:-wal|-shm|-journal)?", "kind": "file"},
    ),
    # src/geo/osm_downloads.py:83-85 (codes by src/geo/osm_regions.is_valid_code), :189, :312
    "osm_regions": (
        {"re": r"downloads\.json(?:\.tmp)?", "kind": "file"},
        {"re": r"(?=[a-z-]{1,64}-latest\.)[a-z]+(?:-[a-z]+)*-latest\.osm\.pbf", "kind": "file"},
    ),
    # src/osm/apply.py:676 and src/osm/reader.py:304, :528
    "osm_work": (
        {"re": r"[A-Z]{3}-[0-9]+\.osc\.gz", "kind": "file"},
        {"re": r"osm-locations\.sqlite(?:-wal|-shm|-journal)?", "kind": "file"},
        {"re": r"osm-locations\.idx", "kind": "file"},
    ),
    # src/geo/ip_geo.py:85: the names it reads (no writer exists)
    "ip_geo": ({"re": r"dbip_city_lite\.csv(?:\.gz)?", "kind": "file"},),
    # src/weather/openmeteo.py:102-124: the old writer's cache files (the app now removes the folder at start)
    "weather_context": ({"re": r"[0-9a-f]{24}\.json", "kind": "file"},),
    # src/timemap/admin_split.py:58-63: the two world files (no writer under the data folder; "detail/" is left and counted)
    "osm_borders": ({"re": r"admin[01]\.world\.json", "kind": "file"},),
}


def shaped_spec(*, shared: bool) -> dict[str, list[dict]]:
    """:data:`SHAPED_DIRS` as plain lists for the uninstall watcher (stdlib only), with the ``own`` shapes left out in a shared
    folder and the temp endings joined to each pattern: both erasers apply ONE definition."""
    out: dict[str, list[dict]] = {}
    for folder, shapes in SHAPED_DIRS.items():
        out[folder] = [
            {"re": f"(?:{s['re']}){_TEMP_ENDING if s['kind'] == 'file' else ''}", "kind": s["kind"],
             **({"second": {"dirs": list(s["second"]["dirs"]), "files": list(s["second"]["files"])}} if s.get("second") else {})}
            for s in shapes if not (shared and s.get("own"))
        ]
    return out


def shaped_match(spec: list[dict], name: str, kind: str) -> dict | None:
    """The shape a first-level entry of a shaped folder fits (by its name and its ``lstat`` kind: ``file`` or ``dir``; a link or
    any other kind fits none), or None: then it is left and counted."""
    if kind not in ("file", "dir"):
        return None
    for shape in spec:
        if shape["kind"] == kind and re.fullmatch(shape["re"], name, flags=re.ASCII):
            return shape
    return None


def second_level_ok(shape: dict, entries: list[tuple[str, str]]) -> bool:
    """R837: whether a folder fitting ``shape`` holds, at its own first level, only the names the shape allows, each of the
    kind it allows (``entries`` as ``(name, lstat kind)``). A shape without ``second`` is the app's whole."""
    second = shape.get("second")
    if not second:
        return True
    for name, kind in entries:
        if not (name in second["dirs"] and kind == "dir" or name in second["files"] and kind == "file"):
            return False
    return True


#: Folders the app owns by NAME and that an erase removes whole, whatever they hold: every app folder that is neither judged by
#: shape (:data:`SHAPED_DIRS`) nor by content (``keys``, R806). The shared-folder notice lists exactly these (R836 S1).
WHOLE_DIRS: tuple[str, ...] = tuple(sorted(APP_DIRS - set(SHAPED_DIRS) - {"keys"}))


#: Endings the app adds to one of its names: an atomic write's temp (``<name>.tmp`` and ``file_lock.temp_name``'s
#: ``<name>.tmp.<pid>.<thread>``), a lock sidecar (``file_lock._SIDECAR``), a damaged or partial copy, a state file kept aside as
#: ``<name>.unreadable-<UTC time>[-n]``, ``<name>.<8 hex>.tmp`` (merge.py's re-index mark), ``<name>.<pid>.<thread>.part`` (collect_perf.py) (``src/safety/state_file.py``, row 1028). Stripped before the
#: name is looked up, so ``app_settings.json.tmp`` is the app's because ``app_settings.json`` is.
STRIP_RE = (r"(?:(?:\.tmp(?:\.\d+\.\d+)?|\.lock|\.damaged|\.part|\.partial|\.unreadable(?:-[0-9]{8}T[0-9]{6}Z(?:-[0-9]+)?)?)+"
            r"|\.[0-9a-f]{8}\.tmp|\.\d+\.\d+\.part)$")  # these two outside the repeated group: a name is then read in one way only

#: Databases whose ``-wal``, ``-shm`` and ``-journal`` are the app's too (the lane files are added at run time).
_DB_NAMES = ("open_omniscience.db", "custody_log.db", "anchors.db")

#: The app's working folders, each holding whole copies of a store while something runs (an encryption or an export, a backup, a restore,
#: a merge check, the two bench tools): a stop leaves one behind. ``leftovers.FOLDERS`` is among them (row 1615, tested).
_WORK_FOLDERS = (".oo-snapshot-", ".oo-backup-", ".restore-", ".merge-probe-", ".bak-build-", ".oo-unlock-", ".oo-wal-")
#: Name shapes the app gives its copies and staging: a retained pre-restore snapshot, a pre-encryption copy, a repair's
#: salvage and damaged copies, a backup or restore staging folder, a reassembling archive part, a free-space scrub file.
_PREFIXES = ("pre-restore-", "pre-encrypt-", ".encrypt-at-next-start.", *_WORK_FOLDERS, ".oo-vllm-pip-build", ".oo_scrub_", "oo-osm-reference-run-", ".oo-linkprobe-")
#: Row 1615: the temps written ``with_suffix(".tmp")``, which drops the ``.json``. These only: a person may have a ``runs.tmp``.
_SHORT_TEMPS = frozenset({"import_queue.tmp", "search_reindex_job.tmp", "search_reindex_report.tmp", "keyword_fold_job.tmp", "keyword_fold_report.tmp"})
_INFIXES = (".salvage-", ".damaged-", ".rebuild-", ".pre-rebuild-")
_SUFFIXES = (".oopart", ".reassembling")


def _configured_db_name() -> tuple[str, ...]:
    """The corpus file's own name when ``DATABASE_URL`` gives it another one: that file is the app's under whatever name."""
    try:
        from src.api.unlock import main_db_path

        p = main_db_path()
    except Exception:  # noqa: BLE001 - the default name is in the list already
        return ()
    return (p.name,) if p is not None and p.name not in _DB_NAMES else ()


def _lane_names() -> tuple[str, ...]:
    try:
        from src.versioned.lanes import all_lanes

        return tuple(spec.filename for spec in all_lanes())
    except Exception:  # noqa: BLE001 - the registry is read by name; a failed import must not make the scope unknowable
        return ("wiki.db", "law.db", "osm.db", "medical.db")


def owned_spec(lanes: tuple[str, ...] | None = None, *, shared: bool = False) -> dict:
    """Every rule :func:`is_app_owned` applies, as plain lists: the exact ``names``, the ``prefixes``, the ``suffixes`` and the
    ``strip`` pattern. With ``shared`` (a folder the app does not own) the :data:`COMMON_NAMES` are left out. The uninstall
    watcher (stdlib only, the app gone) is handed this, so both erasers apply ONE definition."""
    dbs = (*_DB_NAMES, *_configured_db_name(), *(lanes if lanes is not None else _lane_names()))
    names = APP_FILES | APP_DIRS | set(dbs) | {db + s for db in dbs for s in ("-wal", "-shm", "-journal")}
    if shared:
        names = names - COMMON_NAMES
    names |= _SHORT_TEMPS
    prefixes = [*_PREFIXES]
    for db in dbs:
        stem = db.rsplit(".", 1)[0]
        # a repair's salvage and damaged copies (src/database/repair.py), a rebuild's copy and kept file (rebuild.py, R702) and an
        # encryption's in-progress copy, and the unencrypted file it replaced when it was stopped (encrypt_tool.py)
        prefixes += [stem + i for i in _INFIXES] + [db + ".enc-", db + ".replaced-20"]  # with the century of its time stamp, so a person's "wiki.db.replaced-notes" stays theirs
    return {"names": sorted(names), "prefixes": prefixes, "suffixes": list(_SUFFIXES), "strip": STRIP_RE}


def is_app_owned(name: str, *, lanes: tuple[str, ...] | None = None, spec: dict | None = None, shared: bool = False) -> bool:
    """Whether a top-level entry called ``name`` is one the app writes. By name only: nothing is opened."""
    spec = spec if spec is not None else owned_spec(lanes, shared=shared)
    names, prefixes, suffixes = spec["names"], tuple(spec["prefixes"]), tuple(spec["suffixes"])
    for candidate in dict.fromkeys((name, re.sub(spec["strip"], "", name))):
        if candidate and (candidate in names or candidate.startswith(prefixes) or candidate.endswith(suffixes)):
            return True
    return False


#: The folders of a home folder that hold a person's own files, on Linux, macOS and Windows.
_HOME_FOLDERS = ("Desktop", "Documents", "Downloads", "Music", "Pictures", "Videos", "Movies", "Public", "OneDrive")

#: What an operating system or a file manager leaves in any folder; never a sign that the folder holds a person's files.
_OS_CLUTTER = frozenset({".DS_Store", "Thumbs.db", "desktop.ini", "lost+found", ".directory", ".localized"})


def _same(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def _leads_elsewhere(folder: Path) -> bool:
    """Whether the folder's own name is a link or a junction (a link higher up its path does not count). Read on the
    path as written: taking ``..`` out of it as text would name another folder when it follows a link."""
    return os.path.normcase(os.path.realpath(folder)) != os.path.normcase(os.path.join(os.path.realpath(folder.parent), folder.name))


def _default_is_a_link(base: Path) -> bool:
    """Whether ``base`` is the default location (no ``OO_DATA_DIR``) and that name leads to a folder elsewhere (row 1352)."""
    from src.paths import data_dir_path

    if os.getenv("OO_DATA_DIR"):
        return False
    default = data_dir_path()
    return _same(base, default) and _leads_elsewhere(default)


def _in_mount_table(real: Path) -> bool:
    """Whether the system's mount table lists the folder: a folder of the same disk mounted there (a bind mount) shows no other
    device number, so ``os.path.ismount`` does not see it (rows 1326 and 1352)."""
    from src.safety import uninstall

    return os.fspath(real) in uninstall._mount_points()


def chosen_by_app(base: Path) -> bool:
    """Whether the app chose this folder itself: the first-launch step's ``OOS data`` folder, or the default location (no
    ``OO_DATA_DIR``), which is a folder of the app's own name, unless that name is a link or a junction to a folder elsewhere
    (row 1352)."""
    from src.safety.data_location import DATA_SUBDIR

    try:
        name = Path(os.path.realpath(base)).name  # a link called "OOS data" says nothing about the folder it leads to
    except (OSError, ValueError):
        return False
    if name == DATA_SUBDIR:
        return True
    try:
        from src.paths import LAUNCH, data_dir_path

        if LAUNCH.default is not None and _same(base, LAUNCH.default) and not _leads_elsewhere(LAUNCH.default):
            return True  # this install's own default folder, also when it is named in OO_DATA_DIR; a link there proves nothing
        if os.getenv("OO_DATA_DIR"):
            return False
        default = data_dir_path()  # not data_dir(): that one refuses once an erase has started on the folder (row 1352)
        return _same(base, default) and not _default_is_a_link(base)
    except Exception:  # noqa: BLE001 - an unanswerable question is answered "not chosen": the erase then keeps to the app's names
        return False


def _first_other(base: Path) -> bool | None:
    """Whether ``base`` holds an entry the app does not own (stopping at the first: a home folder may hold a million), None
    when it cannot be listed. A COMMON name (``models``, ``cache``...) counts as not the app's here too: a folder holding an
    operator's own ``models`` beside the app's files must never be removed whole."""
    spec = owned_spec(shared=True)
    try:
        it = os.scandir(base)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return _scan_for_other(it, spec)


def _listable(base: Path) -> bool | None:
    """False when ``base`` can be listed (or is gone), None when it cannot: the one question asked of a folder the app chose."""
    try:
        with os.scandir(base) as it:
            next(it, None)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return False


def _scan_for_other(it, spec: dict) -> bool | None:
    try:
        with it:
            for entry in it:
                if entry.name in _OS_CLUTTER or is_app_owned(entry.name, spec=spec):
                    continue
                return True
    except OSError:
        return None
    return False


def folder_scope(base: Path) -> dict:
    """See :func:`_folder_scope`. A question that raises (a path with a NUL byte gives ``ValueError``) is answered broad: an
    erase then keeps to the app's own names, which is the safe side."""
    try:
        return _folder_scope(base)
    except Exception:  # noqa: BLE001 - never raises, and never answers "the app's" when it could not tell
        return {"broad": True, "reason": "unlistable"}


def _folder_scope(base: Path) -> dict:
    """``{"broad": bool, "reason": code | None}`` for the data folder ``base``, read on the folder the path leads to (a link to
    a drive root is a drive root).

    Broad when it is the root of a drive, the home folder, a folder above it or one of its standard folders (Documents,
    Desktop...), a mount point, or, unless the app chose it (:func:`chosen_by_app`), a folder holding any entry the app does
    not own. A folder that cannot be listed is broad, a folder the app chose included: the location checks and this one come
    before the name, so shared always wins over it (R715). Never raises."""
    try:
        real = Path(os.path.realpath(base))
    except (OSError, ValueError):
        real = Path(base)
    reason: str | None = None
    try:
        if real == Path(real.anchor):
            reason = "drive_root"
    except (OSError, ValueError):
        pass
    try:
        home = Path.home()
    except (RuntimeError, OSError):
        home = None
    if reason is None and home is not None:
        if _same(real, home):
            reason = "home"
        elif any(_same(real, p) for p in home.parents):
            reason = "above_home"
        elif any(_same(real, home / d) for d in _HOME_FOLDERS):
            reason = "home_folder"
    if reason is None:
        try:
            if os.path.ismount(real) or _in_mount_table(real):
                reason = "mount_point"
        except (OSError, ValueError):
            pass
    if reason is None:
        # Shared wins over the name (R715): a folder the app chose is still judged unlistable when it cannot be listed.
        other = _listable(real) if chosen_by_app(base) else _first_other(real)
        if other is None:
            reason = "unlistable"
        elif other:
            reason = "shared_folder"
            if _default_is_a_link(base) and _scan_for_other(os.scandir(real), owned_spec()) is False:
                reason = "linked_folder"  # nothing in it but the app's names, and yet not a folder the app may remove whole
    return {"broad": reason is not None, "reason": reason}


def owned_names(folder: Path) -> list[str] | None:
    """The entries of ``folder`` that are the app's by name; None when it cannot be listed."""
    spec = owned_spec()
    try:
        return [n for n in os.listdir(folder) if is_app_owned(n, spec=spec)]
    except FileNotFoundError:
        return []
    except OSError:
        return None


#: Row 1623 (R1236): where ``open-omniscience migrate-countries`` keeps its whole copy of the library, beside the library:
#: ``backups/pre-country-form-<time>/<library's stem>.pre-country-form-<the same time>-<8 hex>.db`` (src/backup/country_migration.py).
#: Judged by the folder's name AND the file's, never by ``backups`` alone, which a person can have too: only these files go.
KEPT_COPY_PARENT = "backups"
KEPT_COPY_FOLDER = r"pre-country-form-([0-9]{8}T[0-9]{6}Z)"
_KEPT_COPY_FILE = r"\.pre-country-form-([0-9]{8}T[0-9]{6}Z)-[0-9a-f]{8}\.db(?:\.partial)?(?:-wal|-shm|-journal)?"


class KeptCopy(NamedTuple):
    """One file of such a copy: ``<parent>/<time folder>/<file>``, where it really is, whether it is on the way that name says (no link
    and no other drive between), so that an erase may take it there, and whether it is on another drive than the folder: no erase
    enters one, so a copy there that is not to be seen later has not gone, its drive has."""

    name: str
    real: str
    direct: bool
    other_drive: bool


def data_folder_stems() -> set[str]:
    """The name, without its ending, that the library has in the data folder: the app's own, and the configured one."""
    return {Path(n).stem for n in (_DB_NAMES[0], *_configured_db_name())}


def kept_copies(folder: Path, stems: set[str]) -> tuple[list[KeptCopy], list[str]]:
    """The files the migration left below ``folder``, for the libraries named ``stems``, and the folders there that could not be looked at,
    or did not answer in time. A person's ``backups``, or one time folder in it, may be on a drive that is away: every look is on a
    thread of its own (row 1603), each time folder's too, so no erase waits for one and one never hides the others."""
    from src.safety.crypto_erase import _all_in_time

    top = folder / KEPT_COPY_PARENT
    if not stems:
        return [], []
    (subs,) = _all_in_time([lambda: [top / n for n in _names_in(top) if re.fullmatch(KEPT_COPY_FOLDER, n, flags=re.ASCII)]])
    if subs is None:
        return [], [str(top)]
    file = "(?:" + "|".join(re.escape(s) for s in sorted(stems)) + ")" + _KEPT_COPY_FILE
    looks = _all_in_time([functools.partial(_kept_copies_in, folder, sub, file) for sub in subs])
    return [c for found in looks for c in found or ()], [str(sub) for sub, found in zip(subs, looks, strict=True) if found is None]


def _kept_copies_in(folder: Path, sub: Path, file: str) -> list[KeptCopy]:
    at = re.fullmatch(KEPT_COPY_FOLDER, sub.name, flags=re.ASCII)
    names = [n for n in _names_in(sub) if (m := re.fullmatch(file, n, flags=re.ASCII)) and at and m.group(1) == at.group(1)]
    if not names:
        return []
    here = os.stat(folder).st_dev
    direct = not any(_leads_elsewhere(p) for p in (sub.parent, sub)) and os.stat(sub).st_dev == here
    out = []
    for n in names:
        with contextlib.suppress(FileNotFoundError):   # gone since it was listed
            mode = os.lstat(sub / n).st_mode   # a link in its place: the copy was moved, and is where the link leads
            if stat.S_ISREG(mode) or stat.S_ISLNK(mode):
                real = os.path.realpath(sub / n)
                try:
                    far = os.stat(real).st_dev != here
                except (OSError, ValueError):   # a link to a place that is not there: its drive may be away
                    far = True
                out.append(KeptCopy(f"{KEPT_COPY_PARENT}/{sub.name}/{n}", real, direct and stat.S_ISREG(mode), far))
    return out


def _names_in(folder: Path) -> list[str]:
    """What is in it; none when it is not there. A link whose target is not there raises: its drive may be unplugged."""
    try:
        return sorted(os.listdir(folder))
    except (FileNotFoundError, NotADirectoryError):
        if os.path.islink(folder) or os.path.isjunction(folder):
            raise
        return []


def stores_in(folder: Path) -> list[str] | None:
    """The app's databases, keys and kept copies in ``folder``, by name; empty when there is none or no such folder, None when it
    cannot be looked into. What an erase that did not reach this folder has left."""
    names = owned_names(folder)
    if names is None:
        return None
    found = [n for n in names if (".db" in n or ".duckdb" in n or n.startswith(("pre-restore-", "pre-encrypt-", *_WORK_FOLDERS)))]
    found += [n for n in names if n in ("at_rest_encryption.json", "custody_pending.jsonl")]
    # the notes, AI runs and bulletins too: they hold what an erase exists to destroy (see COMMON_NAMES)
    for holder in ("keys", "corpus", "annotations", "triage", "bulletin"):
        try:
            if os.listdir(folder / holder):
                found.append(holder)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return None
    copies, unseen = kept_copies(folder, data_folder_stems())   # row 1623
    return [*found, *(c.name for c in copies)] or (None if unseen else [])


def named_places() -> list[tuple[str, Path | None, bool]]:
    """What ``oo.env`` names (``DATABASE_URL``, ``OO_COLUMNAR_DIR``) that this start did not use: the name, its place (None when that
    is not a file or a folder), and whether something is there now. Asked before an erase, for :func:`named_places_left`."""
    from src.paths import LAUNCH

    out: list[tuple[str, Path | None, bool]] = []
    for name in ("DATABASE_URL", "OO_COLUMNAR_DIR"):
        if name in LAUNCH.left_aside:
            places: list[Path | None] = [p for n, p in LAUNCH.elsewhere if n == name]
            out += [(name, p, p is not None and os.path.lexists(p)) for p in places or [None]]
    return out


def named_places_left(named: list[tuple[str, Path | None, bool]], erased: list[Path], *, before: bool = False) -> list[str]:
    """Which of ``named`` may still hold data once the folders in ``erased`` are gone, in words. What was there and has gone was
    erased; what was not there to begin with, or went with the folder it was in, may be on a drive that is not connected. ``before``: asked before the erase, when a place
    inside ``erased`` is still there and will go with it."""
    from src.launch_env import inside

    out: list[str] = []
    for name, place, was_there in named:
        if place is None:
            out.append(name)  # nothing more is known of it
            continue
        within = any(_same(place, e) or inside(place, e) for e in erased)
        if before and within:
            continue
        if place.is_dir():
            if stores_in(place) != []:
                out.append(f"{name} ({place})")
        elif os.path.lexists(place):
            out.append(f"{name} ({place})")
        elif not within and not (was_there and place.parent.is_dir()):
            out.append(f"{name} ({place}, which is not there now: its drive may not be connected)")
    return out


def in_use_not_there(targets: list[Path]) -> list[str]:
    """The library and the columnar store the environment names for this start (``DATABASE_URL``, ``OO_COLUMNAR_DIR``), outside
    ``targets``, when they are not there: one sentence each. Asked before an erase, which reaches both when they are there."""
    from src.launch_env import inside

    out: list[str] = []
    # the name as written, a "?" included, as src/database/session.py opens it
    url = os.environ.get("DATABASE_URL") or ""
    file = url[10:] if url.startswith("sqlite:///") else ""
    for called, place in (("the library's file", file if not file.startswith((":memory:", "file:")) else ""),
                          ("the folder of the analysis store", os.environ.get("OO_COLUMNAR_DIR") or "")):
        if not place or os.path.lexists(place) or any(_same(Path(place), t) or inside(Path(place), t) for t in targets):
            continue
        out.append(f"{called}, {place}, was not there when this erase started. If it was never made, or you erased it before, nothing is "
                   "left of it. If it is on a drive that is not connected, it is still on that drive.")
    return out


#: The startup warning, in English for the log and the terminal; the UI writes it from ``reason`` in its own language.
REASON_TEXT = {
    "home": "your home folder",
    "above_home": "a folder that contains your home folder",
    "home_folder": "one of your own folders (such as Documents or Desktop)",
    "drive_root": "the root of a drive",
    "mount_point": "the top of a mounted drive",
    "shared_folder": "a folder that also holds files this app did not write",
    "linked_folder": "a link to a folder elsewhere",
    "unlistable": "a folder the app cannot list",
}


def startup_warning(base: Path) -> str | None:
    """The sentence logged and printed at start when the data folder is broad, else None."""
    scope = folder_scope(base)
    if not scope["broad"]:
        return None
    return (
        f"The data folder ({base}) is {REASON_TEXT.get(scope['reason'], 'not a folder of its own')}. "
        "The app keeps working, but an emergency wipe or a secure uninstall will remove only the app's own files there "
        "and leave everything else, so the folder itself is not removed. Point OO_DATA_DIR at a folder of its own "
        "(for example a new 'OOS data' folder inside it) to keep the app's data apart."
    )
