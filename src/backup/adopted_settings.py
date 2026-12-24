"""Row 1487 (R1188): settings an import made by an earlier version may have brought in from a backup.

Before row 1487 a restore placed a backup's settings files when this computer had none, and the app then read them as its own
saved settings. The restore is fixed (``merge.merge_side_files``); this module lets the person be told ONCE, from two facts:

* a settings file is in the data folder. Since 0.2.0 the app saves its settings in the library, never writes these files and never
  removes one: one that is there was placed by an import, or is the person's own from before 0.2.0;
* some settings that file covers are not the app's defaults now.

It does not compare the file with the settings in force, nor read any import's record: a crafted backup can spell a value so that
the two differ, or make the import fail after the file was placed, so that no record exists. So it can name a setting the person
chose themselves, which is why its words only ask to check. It changes no setting and returns no value, only fixed codes. It
cannot see a file that was removed since.
"""

from __future__ import annotations

import os
from typing import Any

#: The files the person was told about. Under ``settings.`` so a later import carries it (``merge._CARRIED_SETTINGS_KEYS``).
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


def _seen() -> set[str]:
    from src.config.kv_store import KvReadError, is_damaged, kv_get_json_checked

    try:
        rec = kv_get_json_checked(SEEN_KEY)
    except KvReadError as exc:
        if not is_damaged(exc):
            raise
        rec = None  # a record that holds no answer: ask again, and the answer replaces it
    files = rec.get("files") if isinstance(rec, dict) else None
    return {f for f in files if isinstance(f, str)} if isinstance(files, list) else set()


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


def _changed_areas(file: str) -> set[str]:
    """The areas of ``file`` whose settings are not the app's defaults; all of them when its settings cannot be loaded or its row is damaged."""
    from src.config.kv_store import KvReadError, is_damaged, kv_get_json_checked
    from src.scheduler.settings import _REPAIR_NOTICE_UNCOUNTED

    row, own, rest = _FILES[file]
    try:
        kv_get_json_checked(row)  # a row that cannot be read reads as other settings below: raise instead
        now, default = (vars(s) for s in _in_force(file))
        changed = [n for n, value in default.items() if n not in _REPAIR_NOTICE_UNCOUNTED and now[n] != value]
    except KvReadError as exc:
        if not is_damaged(exc):  # the store itself (locked, busy): the next page load may answer
            raise
        return {rest, *own.values()}  # a value no object: a file holding one is copied into its row and stays there
    except Exception:  # noqa: BLE001 - a crafted file that breaks its loader must not hide itself or the other files
        return {rest, *own.values()}
    return {next((area for start, area in own.items() if name.startswith(start)), rest) for name in changed}


def notice() -> dict[str, list[str]]:
    """``areas`` to check and ``files``, the settings files they are asked about. Nothing when the store cannot be read: the
    question waits for the next page load rather than being asked on a guess."""
    from src.config.kv_store import KvReadError
    from src.paths import data_dir

    base = data_dir()
    found: dict[str, set[str]] = {}
    try:
        waiting = [f for f in _FILES if os.path.lexists(base / f)]
        if waiting:
            seen = _seen()
            found = {f: areas for f in waiting if f not in seen and (areas := _changed_areas(f))}
    except KvReadError:
        found = {}
    named = set().union(*found.values())
    return {"areas": [a for a in AREAS if a in named], "files": list(found)}


def dismiss(files: list[str]) -> None:
    """Record that the notice about ``files`` was read. No setting is touched."""
    from src.config.kv_store import kv_set_json

    seen = _seen()
    told = seen | (set(files) & set(_FILES))
    if told != seen:
        kv_set_json(SEEN_KEY, {"files": sorted(told)})
