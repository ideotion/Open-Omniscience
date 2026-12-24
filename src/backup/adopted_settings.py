"""Row 1487 (R1188): settings an import made by an earlier version may have brought in from a backup.

Before row 1487 a restore placed a backup's settings files when this computer had none, and the app then read them as its own
saved settings. The restore is fixed (``merge.merge_side_files``); this module lets the person be told ONCE. Two questions:

* did an import here take, or already find in place, a settings file its backup held? Read from this library's own record of its
  imports (``merge_batches.report_json``: every version writes it, and an import never brings one in);
* which settings of that file are not the app's defaults now?

It does not compare the file with the settings in force: a crafted file can spell a value so that the two differ (as text, or behind
padding), and the notice would stay silent. So it can name a setting the person chose themselves, which is why its words only ask
to check. It changes no setting and returns no value, only fixed area codes. It cannot see an import that was undone by putting
the library's safety copy back.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import PurePosixPath
from typing import Any

#: The last import the person was told about. Under ``settings.`` so a later import carries it (``merge._CARRIED_SETTINGS_KEYS``).
SEEN_KEY = "settings.adopted_notice"

NETWORK = "network"
DISCOVERY = "discovery"
ANCHORING = "anchoring"
CUSTODY = "custody"
COLLECTION = "collection"
AI = "ai"
PREFERENCES = "preferences"
AREAS = (NETWORK, DISCOVERY, ANCHORING, CUSTODY, COLLECTION, AI, PREFERENCES)

#: Per settings file: its row, the area of the fields whose name starts so, and the area of every other field.
_FILES: dict[str, tuple[str, dict[str, str], str]] = {
    "safety_settings.json": ("settings.safety", {"discovery_external_enabled": DISCOVERY}, NETWORK),
    "custody_settings.json": ("settings.custody", {"anchoring_mode": ANCHORING}, CUSTODY),
    "scheduler_settings.json": ("settings.scheduler", {}, COLLECTION),
    "app_settings.json": ("settings.app", {"ai_": AI, "llm_": AI}, PREFERENCES),
}
#: A record longer than this is not parsed: it counts as one that took every settings file.
_RECORD_MAX = 64 * 1024 * 1024

#: The answer for one library and its newest import, kept for this process: records do not change once written.
_CACHE: dict[tuple[str, int, int], tuple[int, frozenset[str]]] = {}


def _file_named(name: str) -> str | None:
    """The settings file a record's name reached. An older version kept the name as the backup spelled it (``./x``, other case)."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    last = parts[-1].casefold().rstrip(". ") if parts else ""
    return last if last in _FILES else None


def _files_taken(record: str) -> set[str]:
    """The settings files one import took from its backup, or found here with the very same bytes."""
    if len(record) > _RECORD_MAX:
        return set(_FILES)
    try:
        report = json.loads(record)
    except (ValueError, RecursionError):
        return set(_FILES)  # a record nobody can read is not evidence that nothing was taken
    side = report.get("side_files") if isinstance(report, dict) else None
    state = side.get("state") if isinstance(side, dict) else None
    out: set[str] = set()
    for name, entry in state.items() if isinstance(state, dict) else ():
        file = _file_named(name)
        if file is None or not isinstance(entry, dict):
            continue
        # The same bytes here as in the backup: a name listed twice was placed by its first entry and reported by its second.
        if entry.get("action") == "restored" or (entry.get("action") == "kept-local" and entry.get("differs") is False):
            out.add(file)
    return out


def _seen() -> int:
    from src.config.kv_store import kv_get_json_checked

    rec = kv_get_json_checked(SEEN_KEY)
    batch = rec.get("batch") if isinstance(rec, dict) else None
    return batch if isinstance(batch, int) and not isinstance(batch, bool) else 0


def _imports_since(seen: int) -> tuple[int, frozenset[str]]:
    """The newest import after ``seen`` that took a settings file, and the files those imports took."""
    from sqlalchemy import text

    from src.database.session import engine

    with engine.connect() as con:
        newest = con.execute(text("SELECT COALESCE(MAX(id), 0) FROM merge_batches")).scalar() or 0
        if newest <= seen:
            return 0, frozenset()
        key = (str(engine.url), seen, newest)
        if key in _CACHE:
            return _CACHE[key]
        last, files = 0, set()
        rows = con.execute(
            text("SELECT id, substr(report_json, 1, :n) FROM merge_batches WHERE id > :seen "
                 "AND instr(lower(report_json), '_settings.json') > 0 ORDER BY id"),
            {"seen": seen, "n": _RECORD_MAX + 1},
        )
        for batch, record in rows:
            taken = _files_taken(record)
            if taken:
                last = batch
                files |= taken
    _CACHE.clear()  # one library, one newest import: the earlier answers are never asked again
    _CACHE[key] = (last, frozenset(files))
    return _CACHE[key]


def _in_force(file: str) -> tuple[Any, Any]:
    """The settings in force and the app's defaults, for one settings file."""
    if file == "safety_settings.json":
        from src.safety.settings import SafetySettings, load_settings

        return load_settings(), SafetySettings()
    if file == "custody_settings.json":
        from src.custody.settings import CustodySettings
        from src.custody.settings import load_settings as load_custody

        return load_custody(), CustodySettings()
    if file == "scheduler_settings.json":
        from src.scheduler.settings import SchedulerSettings
        from src.scheduler.settings import load_settings as load_scheduler

        return load_scheduler(), SchedulerSettings()
    from src.config.app_settings import AppSettings
    from src.config.app_settings import load_settings as load_app

    return load_app(), AppSettings()


def _changed_areas(files: frozenset[str]) -> list[str]:
    from src.config.kv_store import kv_get_json_checked
    from src.scheduler.settings import _REPAIR_NOTICE_UNCOUNTED

    found: set[str] = set()
    for file in files:
        row, own, rest = _FILES[file]
        kv_get_json_checked(row)  # a row that cannot be read reads as other settings below: raise instead
        now, default = _in_force(file)
        have = asdict(now)
        for name, value in asdict(default).items():
            if name not in _REPAIR_NOTICE_UNCOUNTED and have[name] != value:
                found.add(next((area for start, area in own.items() if name.startswith(start)), rest))
    return [a for a in AREAS if a in found]


def notice() -> dict[str, Any]:
    """``areas`` to check and ``batch``, the import they are asked about. No areas when the store cannot be read: the question
    waits for the next page load rather than being asked on a guess."""
    from src.config.kv_store import KvReadError

    try:
        batch, files = _imports_since(_seen())
        areas = _changed_areas(files) if files else []
    except KvReadError:
        return {"areas": [], "batch": 0}
    return {"areas": areas, "batch": batch if areas else 0}


def dismiss(batch: int) -> None:
    """Record that the notice about the imports up to ``batch`` was read. No setting is touched."""
    from src.config.kv_store import kv_set_json

    seen = _seen()
    known, _files = _imports_since(seen)
    if seen < batch <= known:  # never past what the notice was about: a later import is asked about again
        kv_set_json(SEEN_KEY, {"batch": batch})
