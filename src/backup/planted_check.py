"""Row 604 (R897): what a backup restored before version 0.6 may have written that the app does not write.

Before row 603 a restore wrote a backup's settings members under any name the manifest gave (when no file of that name
existed) and appended its log members to any file of the data folder named like them, the app's database and settings files
included. A backup is foreign input: anyone can sign one. The saved import reports keep the full record of what each restore
did, so this module reads them, and the data folder, and says:

* :func:`scan` -- the COUNTS (no names, no paths: they go into diagnostics) and, for the screen only, the files themselves,
  split in two: files a restore CREATED under a name the app does not write, and app files a log merge ADDED lines to.

It changes nothing: nothing is moved, deleted or rewritten. What it cannot see is said with the result (``limits``): a report
that was deleted, a key placed under one of this app's own key names by the keys step, and a header a database later wrote over
(in WAL mode a checkpoint grows the file over bytes past its end, measured on row 604).
"""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from src.backup.artifact import _LOG_FILES, _STATE_FILES

#: The line a pre-0.6 log merge wrote ahead of the lines it appended (src/backup/merge.py, the logs role).
#: The merge wrote in text mode, so on Windows its header line ends in "\r\n".
_HEADER = re.compile(rb'\{"merged_from": "[0-9a-f]{16}", "lines": [0-9]+\}\r?\n')
_HEADER_MAX = 64  # bytes one header can take: the overlap kept between two chunks of a streamed read
_CHUNK = 4 * 1024 * 1024
#: A top-level file up to this size is read whole for a header; of a larger one a saved report names, only the LAST this many bytes
#: (a log merge appended at the end; a report a backup carried could name a database of many GB, and the check runs on every visit).
_WHOLE_READ_MAX = 64 * 1024 * 1024
_TAIL_READ_MAX = 256 * 1024 * 1024
#: A saved report larger than this is counted unreadable rather than parsed.
_REPORT_MAX = 64 * 1024 * 1024

_STATE_NAMES = frozenset(_STATE_FILES)
_LOG_NAMES = frozenset(_LOG_FILES)

#: Folders whose ``*.json`` files the app lists and shows as its own content (annotations, import reports, bulletins).
_CONTENT_FOLDERS = (("annotations", "imported"), ("import_reports",), ("bulletin", "editions"))

#: How the app reads a file the restore created (``reads`` in a created entry):
READS_FIXED = "fixed"  # a top-level name the app writes, opened by that name
READS_CONTENT = "content"  # a ``*.json`` in a folder the app lists as content
READS_MAYBE = "maybe"  # inside another folder the app uses: not traced, so never called "not needed"
READS_RUNS = "runs"  # inside a folder whose files the optional vLLM server RUNS (R898 (5)): move it out before using that feature
READS_NO = "no"  # not a name or folder the app writes

#: Top-level folders whose files run as code when the optional vLLM server starts or installs (R898 (5), measured on row 604):
#: its own Python environment (a ``.pth`` in site-packages runs at every interpreter start) and its compute caches (generated
#: modules and compiled kernels it loads).
_RUNS_FOLDERS = frozenset({"vllm_venv", "cache"})

#: What was measured (row 604) about an app file with added lines (``kind`` in an appended entry).
KIND_DATABASE = "database"
KIND_SETTINGS = "settings"
KIND_CONNECTION = "connection"
KIND_CONSENT = "consent"
KIND_OTHER = "other"

#: Settings files whose value lives in the database row since D1, by file name: the row's key.
_SETTINGS_ROWS = {
    "app_settings.json": "settings.app",
    "scheduler_settings.json": "settings.scheduler",
    "custody_settings.json": "settings.custody",
}
_CONNECTION_FILE = "safety_settings.json"
_CONNECTION_ROW = "settings.safety"
_CONSENT_FILE = "legal_consent.json"


#: Names per role read from one report: a crafted report of a million names would otherwise make every visit to the screen slow.
#: Every name is still COUNTED; past this many, a report's names are not classified or listed.
_NAMES_PER_REPORT = 10_000

_SPEC: dict[str, Any] | None = None  # data_scope's rules, built once per scan (they read the lane registry and the corpus path)


def _owned(name: str) -> bool:
    """Whether a top-level name is one the app writes, compared case-folded too: on a case-insensitive drive (macOS, Windows)
    ``VLLM_VENV`` IS the app's ``vllm_venv``."""
    from src.safety.data_scope import is_app_owned, owned_spec

    spec = _SPEC if _SPEC is not None else owned_spec()
    return is_app_owned(name, spec=spec) or is_app_owned(name.casefold(), spec=spec)


#: The endings of the app's database files and their side files: never offered to be moved, whatever the database is called.
_DB_ENDINGS = (".db", ".db-wal", ".db-shm", ".db-journal", ".duckdb", ".duckdb.wal", ".duckdb.kdf")


def _parts(rel: str) -> tuple[str, ...] | None:
    """``rel`` as its segments, "\\" read as "/" (as on Windows), or ``None`` when it is not a plain relative path. The ONE reading
    both the classification and the disk look-up use, so a name cannot be one thing to one and another to the other."""
    p = PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or not p.parts or any(seg in ("", ".", "..") or ":" in seg for seg in p.parts):
        return None
    # A segment Windows reads as ANOTHER name (a trailing dot or space is stripped; "~" spells an 8.3 short name) could reach an
    # app file under a spelling no list knows: such a name is counted, never classified or listed.
    if any(seg[-1] in ". " or "~" in seg for seg in p.parts):
        return None
    return p.parts


def _never_listed(parts: tuple[str, ...]) -> bool:
    """The app's own database files and its keys folder are never offered to be moved: a report a backup carried can name them,
    and nothing in a report tells such a report from this app's own (R898 (3)). They stay in the counts."""
    top = parts[0].casefold()
    return top == "keys" or (len(parts) == 1 and top.endswith(_DB_ENDINGS))


def _reads(rel: str) -> str:
    """How the app reads a file the restore created at ``rel`` (a path under the data folder), on the segments :func:`_parts`
    gives, folder names compared case-folded."""
    parts = _parts(rel)
    if not parts:
        return READS_NO
    if len(parts) == 1:
        return READS_FIXED if _owned(parts[0]) else READS_NO
    folded = tuple(seg.casefold() for seg in parts)
    if folded[0] in _RUNS_FOLDERS:
        return READS_RUNS
    for folder in _CONTENT_FOLDERS:
        if folded[: len(folder)] == folder and len(parts) == len(folder) + 1 and folded[-1].endswith(".json"):
            return READS_CONTENT
    return READS_MAYBE if _owned(parts[0]) else READS_NO


def _regular(path: Path) -> os.stat_result | None:
    """``path``'s own status when it is a regular file, never following a link (a FIFO, a device or a link out of the folder is
    not read)."""
    try:
        st = path.lstat()
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _has_header(path: Path, size: int) -> bool:
    """Whether ``path`` holds a log merge header: read in chunks with an overlap, so a header across two chunks is found. Of a file
    larger than :data:`_TAIL_READ_MAX`, only its last that many bytes are read."""
    # Through ``store_reader``: this runs over every small file of the data folder, the library in use with its log and log index included, and on
    # Linux and macOS a plain open and close of those would drop the locks this program holds on them (R789).
    from src.database.connect import read_at, store_reader

    tail = b""
    at = max(0, size - _TAIL_READ_MAX)
    with store_reader(path) as fd:
        while True:
            chunk = read_at(fd, _CHUNK, at)
            if not chunk:
                return False
            if _HEADER.search(tail + chunk):
                return True
            tail = chunk[-_HEADER_MAX:]
            at += len(chunk)


def _row_present(key: str) -> bool | None:
    """Whether the settings row ``key`` is stored (``None`` when the store cannot say)."""
    try:
        from src.config.kv_store import kv_get_json_checked

        return kv_get_json_checked(key) is not None
    except Exception:  # noqa: BLE001 - an unreadable store is "cannot say", never a guess either way
        return None


def _kind(name: str) -> tuple[str, bool | None]:
    """The measured kind of an app file with added lines, and (settings and connection files) whether the row is stored."""
    from src.safety import data_scope

    if name in data_scope._DB_NAMES or name.endswith((".db", ".duckdb")):
        return KIND_DATABASE, None
    if name in _SETTINGS_ROWS:
        return KIND_SETTINGS, _row_present(_SETTINGS_ROWS[name])
    if name == _CONNECTION_FILE:
        return KIND_CONNECTION, _row_present(_CONNECTION_ROW)
    if name == _CONSENT_FILE:
        return KIND_CONSENT, None
    return KIND_OTHER, None


def _read_report(path: Path) -> dict | None:
    st = _regular(path)
    if st is None or st.st_size > _REPORT_MAX:
        return None
    try:
        with open(path, "rb") as fh:
            raw = fh.read(_REPORT_MAX + 1)
        if len(raw) > _REPORT_MAX:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):  # a report nested past the parser's depth is unreadable, never the end of the check
        return None
    return data if isinstance(data, dict) else None


def _reports_restored(report: dict) -> int:
    """How many import reports this restore placed from its backup (the restore record keeps a count, not names)."""
    side = report.get("side_files")
    docs = side.get("documents") if isinstance(side, dict) else None
    entry = docs.get("import_reports") if isinstance(docs, dict) else None
    n = entry.get("restored") if isinstance(entry, dict) else None
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else 0


def _outside(report: dict) -> tuple[list[str], list[str]]:
    """The settings restores and the log merges of one report whose names are not in their role's list."""
    side = report.get("side_files")
    if not isinstance(side, dict):
        return [], []
    settings: list[str] = []
    state = side.get("state")
    if isinstance(state, dict):
        for name, entry in list(state.items()):
            if name in _STATE_NAMES or not isinstance(entry, dict) or entry.get("action") != "restored":
                continue
            settings.append(str(name))
    merges: list[str] = []
    logs = side.get("logs")
    if isinstance(logs, dict):
        for name, entry in logs.items():
            if name in _LOG_NAMES or not isinstance(entry, dict):
                continue
            if not (entry.get("appended") or entry.get("undecodable_lines_withheld")):
                continue
            merges.append(str(name))
    return settings, merges


def _inside(base: Path, rel: str) -> Path | None:
    """``rel`` under ``base``, or ``None`` when it is not a plain relative path that stays there."""
    parts = _parts(rel)
    return None if parts is None else base.joinpath(*parts)


def scan(base: Path | None = None, reports: Path | None = None) -> dict[str, Any]:
    """Read every saved import report and the data folder. Returns ``counts`` (for diagnostics) and ``created`` / ``appended``
    (names for the screen only, never for diagnostics, exports or logs). Changes nothing."""
    global _SPEC
    from src.safety.data_scope import owned_spec

    _SPEC = owned_spec()
    try:
        return _scan(base, reports)
    finally:
        _SPEC = None


def _scan(base: Path | None, reports: Path | None) -> dict[str, Any]:
    if base is None:
        from src.paths import data_dir

        base = data_dir()
    if reports is None:
        from src.backup.import_reports import _reports_dir

        reports = _reports_dir()
    read = unreadable = settings_n = merges_n = from_backups = 0
    created: dict[str, str] = {}
    named_merges: set[str] = set()
    if reports.is_dir():
        for p in sorted(reports.glob("*.json")):
            report = _read_report(p)
            if report is None:
                unreadable += 1
                continue
            read += 1
            from_backups += _reports_restored(report)
            settings, merges = _outside(report)
            settings_n += len(settings)
            merges_n += len(merges)
            for rel in settings[:_NAMES_PER_REPORT]:
                if rel not in created:
                    created[rel] = _reads(rel)
            named_merges.update(merges[:_NAMES_PER_REPORT])

    from src.database.connect import room_for_a_reader

    appended: dict[str, dict[str, Any]] = {}
    candidates: dict[str, str] = {n.casefold(): n for n in sorted(named_merges)}  # one read per file on a case-insensitive drive
    try:
        for entry in base.iterdir():
            st = _regular(entry)
            if entry.name in _LOG_NAMES or st is None:
                continue
            if st.st_size <= _WHOLE_READ_MAX:
                candidates[entry.name.casefold()] = entry.name
    except OSError:
        pass
    for name in sorted(candidates.values()):
        path = _inside(base, name)
        if path is None or "/" in name or "\\" in name:
            continue
        st = _regular(path)
        room_for_a_reader()  # outside the ``try``: with no room the check could not be run, and says so, never "nothing found" (row 1721)
        try:
            if st is None or not _has_header(path, st.st_size):
                continue
        except OSError:
            continue
        if _owned(name):
            kind, row = _kind(name)
            appended[name] = {"kind": kind, "row_present": row}
        else:
            created.setdefault(name, READS_NO)  # a log merge MADE this file: no file of the app has that name

    present = {}
    for rel, reads in created.items():
        parts = _parts(rel)
        if parts is None or _never_listed(parts):
            continue
        if _regular(base.joinpath(*parts)) is not None:
            present[rel] = reads
    return {
        "counts": {
            "reports_read": read,
            "reports_unreadable": unreadable,
            # a backup's own import reports: nothing in a report tells one from this app's own (no field a backup cannot
            # write), so they are counted and said, never told apart (R898 (3))
            "reports_from_backups": from_backups,
            "settings_restores_outside_list": settings_n,
            "log_merges_outside_list": merges_n,
            "data_files_with_log_header": len(appended),
        },
        "created": [{"name": rel, "reads": reads} for rel, reads in sorted(present.items())],
        "appended": [{"name": name, **facts} for name, facts in sorted(appended.items())],
    }


def counts_only(result: dict[str, Any]) -> dict[str, int]:
    """The part of :func:`scan`'s result that may leave this screen: counts, never a name or a path."""
    return dict(result["counts"])
