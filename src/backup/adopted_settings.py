"""Row 1487 (R1188): settings an import made by an earlier version may have brought in from a backup.

Before row 1487 a restore placed a backup's settings files when this computer had none, and the app then read them as its own
saved settings. The restore is fixed (``merge.merge_side_files``); this module finds what an earlier one may have left, so the
person can be told ONCE. It names an area of settings only when all three hold:

* a saved import report says a restore placed that settings file;
* the file is still in the data folder;
* a value in it, different from the app's default, is the value in force now.

It changes nothing and returns no value, only the fixed area codes. It cannot see a restore whose report was deleted or that kept
none, or a file moved away since. It cannot tell a person's own backup from someone else's, which is why the notice says "may".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: Where the dismissed areas are kept. Under ``settings.`` so a later import carries it (``merge._CARRIED_SETTINGS_KEYS``).
DISMISSED_KEY = "settings.adopted_notice"

CONNECTION = "connection"
DISCOVERY = "discovery"
ANCHORING = "anchoring"
COLLECTION = "collection"

#: Per settings file, its fields and the area each belongs to. ``None``: every field the scheduler settings have.
_FIELDS: dict[str, dict[str, str] | None] = {
    "safety_settings.json": {
        "fetch_mode": CONNECTION,
        "http_proxy": CONNECTION,
        "http_proxies": CONNECTION,
        "discovery_external_enabled": DISCOVERY,
    },
    "custody_settings.json": {"anchoring_mode": ANCHORING},
    "scheduler_settings.json": None,
}
#: A settings file is a few kB; one larger than this is not read.
_FILE_MAX = 4 * 1024 * 1024


def _in_force(name: str) -> tuple[Any, Any]:
    """The settings in force and the app's defaults, for one settings file."""
    if name == "safety_settings.json":
        from src.safety.settings import SafetySettings, load_settings

        return load_settings(), SafetySettings()
    if name == "custody_settings.json":
        from src.custody.settings import CustodySettings
        from src.custody.settings import load_settings as load_custody

        return load_custody(), CustodySettings()
    from src.scheduler.settings import SchedulerSettings
    from src.scheduler.settings import load_settings as load_scheduler

    return load_scheduler(), SchedulerSettings()


def _file_values(path: Path) -> dict:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _FILE_MAX:
            return {}
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _plain(value: Any) -> Any:
    """A value as its settings file spells it: a tuple reads back as a list, and text is stored stripped."""
    if isinstance(value, tuple):
        return list(value)
    return value.strip() if isinstance(value, str) else value


def _same(a: Any, b: Any) -> bool:
    a, b = _plain(a), _plain(b)
    return type(a) is type(b) and bool(a == b)


def _placed_by_a_restore(names: set[str]) -> set[str]:
    """Which of ``names`` a saved import report says a restore placed."""
    from src.backup.import_reports import _reports_dir
    from src.backup.planted_check import _read_report

    reports = _reports_dir()
    found: set[str] = set()
    for p in sorted(reports.glob("*.json")) if reports.is_dir() else ():
        side = (_read_report(p) or {}).get("side_files")
        state = side.get("state") if isinstance(side, dict) else None
        for name in names - found:
            entry = state.get(name) if isinstance(state, dict) else None
            if isinstance(entry, dict) and entry.get("action") == "restored":
                found.add(name)
        if found == names:
            break
    return found


def adopted_areas() -> list[str]:
    """The areas whose settings in force match a settings file an earlier restore placed. The cheap question comes first: the
    reports are read only when such a file is there and one of its values is in force."""
    from src.paths import data_dir

    base = data_dir()
    by_file: dict[str, set[str]] = {}
    for name, fields in _FIELDS.items():
        values = _file_values(base / name)
        if not values:
            continue
        now, default = _in_force(name)
        areas = {
            fields[k] if fields is not None else COLLECTION
            for k, v in values.items()
            if (k in fields if fields is not None else hasattr(default, k))
            and _same(v, getattr(now, k)) and not _same(v, getattr(default, k))
        }
        if areas:
            by_file[name] = areas
    if not by_file:
        return []
    placed = _placed_by_a_restore(set(by_file))
    found = set().union(*(by_file[n] for n in placed)) if placed else set()
    return [a for a in (CONNECTION, DISCOVERY, ANCHORING, COLLECTION) if a in found]


def _dismissed() -> list[str]:
    from src.config.kv_store import kv_get_json

    rec = kv_get_json(DISMISSED_KEY)
    areas = rec.get("areas") if isinstance(rec, dict) else None
    return [a for a in areas if isinstance(a, str)] if isinstance(areas, list) else []


def notice() -> dict[str, Any]:
    """``areas``: what the notice names, empty once each was dismissed."""
    areas = adopted_areas()
    seen = set(_dismissed()) if areas else set()
    return {"areas": [a for a in areas if a not in seen]}


def dismiss() -> dict[str, Any]:
    """Record that the areas found now were shown. No setting is touched."""
    areas = adopted_areas()
    if areas:
        from src.config.kv_store import kv_set_json

        kv_set_json(DISMISSED_KEY, {"areas": sorted(set(areas) | set(_dismissed()))})
    return {"areas": []}
