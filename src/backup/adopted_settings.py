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

Row 1512: the same notice lists, once, the AI extractors that came from an import and run by themselves. It switches none of them off. The question closes
for good at the first page load that finds none: an import by this version brings none in that state, so one that runs later was
switched on here. (One that came disabled but ticked is not asked about either: enabling it is done in the form that shows the tick.)
"""

from __future__ import annotations

import logging
import os
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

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


_PROMPTS_LISTED = 50
_LABEL_MAX = 80  # what the editor accepts; a backup can hold a longer one


def _seen_record() -> dict:
    from src.config.kv_store import KvReadError, is_damaged, kv_get_json_checked

    try:
        rec = kv_get_json_checked(SEEN_KEY)
    except KvReadError as exc:
        if not is_damaged(exc):
            raise
        rec = None  # a record that holds no answer: ask again, and the answer replaces it
    return rec if isinstance(rec, dict) else {}


def _seen(rec: dict) -> set[str]:
    files = rec.get("files")
    return {f for f in files if isinstance(f, str)} if isinstance(files, list) else set()


def _imported_auto_prompts() -> tuple[list[str], int] | None:
    """The labels (the first ones) and the number of the AI extractors an import brought that run by themselves on new articles:
    those the runner is asked to take (``ai_layer.auto.due_auto_prompts``). ``None`` when the library could not be asked. A label is
    read as bytes: one that is no text must not hide the others."""
    from src.config.kv_store import _db_path, _open

    path = _db_path()
    if path is None or not os.path.exists(path):
        return None
    due = (
        "FROM ai_custom_prompt p WHERE p.enabled IS 1 AND p.run_on_ingest IS 1 AND EXISTS "
        "(SELECT 1 FROM merged_rows r WHERE r.table_name = 'ai_custom_prompt' AND r.row_id = p.id)"
    )
    try:
        con = _open(path, read_only=True)
        try:
            total = con.execute(f"SELECT COUNT(*) {due}").fetchone()[0]  # noqa: S608  # nosec B608 # a constant
            rows = con.execute(
                f"SELECT CAST(substr(p.label, 1, {_LABEL_MAX}) AS BLOB) {due} ORDER BY p.id LIMIT {_PROMPTS_LISTED}"  # noqa: S608  # nosec B608 # constants
            ).fetchall()
        finally:
            con.close()
    except Exception as exc:  # noqa: BLE001 - locked, busy or without the tables: the next page load may answer
        log_failure(_LOG, "the imported AI extractors could not be read", exc, level=logging.DEBUG)
        return None
    return [(label or b"").decode("utf-8", "replace").strip() or "?" for (label,) in rows], total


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


def notice() -> dict[str, Any]:
    """``areas`` to check and ``files``, the settings files they are asked about; when there are any, ``prompts``, the labels of the imported AI
    extractors that run by themselves, and ``prompts_more``, how many it does not list. Nothing when the store cannot be read: the
    question waits for the next page load rather than being asked on a guess."""
    from src.config.kv_store import KvReadError, kv_swap_epoch
    from src.paths import data_dir

    base = data_dir()
    found: dict[str, set[str]] = {}
    prompts: list[str] = []
    total = 0
    try:
        rec = _seen_record()
        waiting = [f for f in _FILES if os.path.lexists(base / f)]
        if waiting:
            seen = _seen(rec)
            found = {f: areas for f in waiting if f not in seen and (areas := _changed_areas(f))}
        if rec.get("prompts") is not True:
            swap = kv_swap_epoch()
            asked = _imported_auto_prompts()
            if asked is not None:
                prompts, total = asked
                if not total:
                    _close_the_prompts_question(swap)
    except KvReadError:
        found = {}
    named = set().union(*found.values())
    out: dict[str, Any] = {"areas": [a for a in AREAS if a in named], "files": list(found)}
    if prompts:
        out |= {"prompts": prompts, "prompts_more": total - len(prompts)}
    return out


def _close_the_prompts_question(swap: int) -> None:
    """Never makes a page load wait for a restore or another writer, nor answers for a library switched in since ``swap``: a later load does it."""
    from src.config.kv_store import save_would_wait

    try:
        if not save_would_wait():
            dismiss([], True, expect_swap=swap)
    except Exception as exc:  # noqa: BLE001 - refused or failed: a later page load does it
        log_failure(_LOG, "the answer about imported AI extractors was not recorded", exc, level=logging.DEBUG)


def dismiss(files: list[str], prompts: bool = False, *, expect_swap: int | None = None) -> None:
    """Record that the notice about ``files``, and with ``prompts`` the one about the AI extractors, was read. Nothing else is touched."""
    from src.config.kv_store import kv_set_json

    rec = _seen_record()
    told: dict[str, Any] = {"files": sorted(_seen(rec) | (set(files) & set(_FILES)))}
    if prompts or rec.get("prompts") is True:
        told["prompts"] = True
    if told != rec:
        kv_set_json(SEEN_KEY, told, expect_swap=expect_swap)
