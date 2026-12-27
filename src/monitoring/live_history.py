"""The live statistics by day: each counter's total and its highest minute, kept for ninety days.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Asked by the maintainer on 2026-12-27 (R1256): a small daily history of the numbers, on disk.

WHAT IT KEEPS. ``live_stats_days.json`` in the data folder: per calendar day of this computer, and per counter of
:mod:`src.monitoring.live_stats` and :mod:`src.monitoring.live_ai`, two whole numbers: how much that day, and the highest 60
seconds of it (0: not measured, as for the rows of an import). No name, no title, no address, no model.

  * BOUNDED: :data:`KEEP_DAYS` days of about thirty pairs of numbers, a few tens of kilobytes.
  * It is about THIS COMPUTER, like the vitals history beside it: it is in no backup, an import never brings one or changes
    this one, and the diagnostics export does not hold it. The wipe and the uninstall remove it with the data folder
    (``src/safety/data_scope.py`` knows its name), and nothing writes it again into an erased folder.
  * It costs the library nothing: it is not in the database, and no counter reads the library.
  * Written every five minutes when something was counted, and at a clean end: a crash loses up to five minutes.
  * A count belongs to the day in which it was taken, to within the five seconds of the tick.
"""

from __future__ import annotations

import datetime
import json
import logging
import threading
import time
from typing import Any

from src.monitoring import live_stats as ls
from src.paths import data_dir

_LOG = logging.getLogger("monitoring.live_history")

KEEP_DAYS = 90
FLUSH_S = 300.0
_SCHEMA = 1

#: The columns of the table, each a counter and its words (a key in every locale).
COLUMNS = (
    ("articles_stored", "Articles downloaded", "count"),
    ("fetches_failed", "Failed downloads", "count"),
    ("articles_analysed", "Articles analysed", "count"),
    ("keywords_new", "New keywords", "count"),
    ("sources_new", "New sources", "count"),
    ("import_articles", "Articles copied by imports", "count"),
    ("bytes_collected", "Collected", "bytes"),
    ("bytes_map", "Maps", "bytes"),
    ("bytes_wiki", "Wikipedia", "bytes"),
    ("bytes_model", "AI models from Ollama", "bytes"),
    ("ai_answers", "AI answers", "count"),
    ("ai_failed", "Failed AI answers", "count"),
    ("ai_summary", "Summaries", "count"),
    ("ai_translation", "Translations", "count"),
    ("ai_keywords", "Articles read for AI keywords", "count"),
    ("ai_prompts", "Articles read with your own prompts", "count"),
    ("ai_tokens_written", "Tokens written by the AI", "count"),
)

_LOCK = threading.Lock()  # the days in memory and the file
_DAYS: dict[str, dict[str, list[int]]] | None = None  # None: not read yet
_TODAY: str | None = None
_NEW_DAY = float("-inf")  # when midnight was noticed
_LAST_FLUSH = float("-inf")
_DIRTY = False


def _path():
    return data_dir() / "live_stats_days.json"


def _today() -> str:
    return datetime.date.today().isoformat()


def _read() -> dict[str, dict[str, list[int]]]:
    """The days of the file, without what is not a day, a counter or a pair of whole numbers. No file, or one that is no JSON of
    this build, is no history. A file that is there and cannot be read now raises ``OSError``: it is not written over."""
    try:
        got = json.loads(_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    days = got.get("days") if isinstance(got, dict) and got.get("schema") == _SCHEMA else None
    out: dict[str, dict[str, list[int]]] = {}
    known = {*ls._RATES, "import_articles", "import_keywords"}
    for day, cells in days.items() if isinstance(days, dict) else ():
        if _is_day(day) and isinstance(cells, dict):
            out[day] = {k: v for k, v in cells.items() if k in known and isinstance(v, list) and len(v) == 2 and all(map(_whole, v))}
    return {day: out[day] for day in sorted(out)[-KEEP_DAYS:]}


def _is_day(text: str) -> bool:
    try:
        return datetime.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def _whole(n: Any) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 2**53


def _collect(day: str) -> None:
    """Move what was counted since the last call into ``day``. Holds ``_LOCK``."""
    global _DAYS, _DIRTY
    if _DAYS is None:
        _DAYS = _read()
    for key, (n, peak) in ls.take().items():
        if n:
            here = _DAYS.setdefault(day, {}).setdefault(key, [0, 0])
            here[0] += n
            here[1] = min(here[0], max(here[1], peak))  # after midnight the 60 seconds still hold what came before it
            _DIRTY = True
    for old in sorted(_DAYS)[:-KEEP_DAYS]:
        del _DAYS[old]


def tick() -> None:
    """Called every five seconds: notices midnight, and writes the file every five minutes."""
    global _TODAY, _NEW_DAY
    day = _today()
    with _LOCK:
        if _TODAY is not None and day != _TODAY:
            _collect(_TODAY)
            _NEW_DAY = ls._clock()
        _TODAY = day
        if ls._clock() - _NEW_DAY <= ls.WINDOW_S + 5:  # until yesterday's last minute is out of the 60 seconds, each peak is
            _collect(day)  # held against the day's total as it was at that moment
        due = time.monotonic() - _LAST_FLUSH >= FLUSH_S
    if due:
        flush()


def flush() -> None:
    """Write the days now, if anything was counted since the last time. Best-effort: a full drive costs the history, not the app."""
    global _LAST_FLUSH, _DIRTY
    from src.safety.file_lock import atomic_replace

    with _LOCK:
        _LAST_FLUSH = time.monotonic()
        try:
            _collect(_TODAY or _today())
            if not _DIRTY:
                return
            atomic_replace(_path(), json.dumps({"schema": _SCHEMA, "days": _DAYS}, separators=(",", ":")), fsync=False,
                           sweep_every_s=300.0)
            _DIRTY = False
        except Exception as exc:  # noqa: BLE001 - see above
            _LOG.debug("live statistics: the daily file was not written (%s)", type(exc).__name__, exc_info=False)


def days() -> dict[str, Any]:
    """The table: the newest day first, each cell the day's total and its highest minute, ``None`` where nothing was counted."""
    with _LOCK:
        _collect(_TODAY or _today())
        rows = [{"day": d, "cells": [(_DAYS or {})[d].get(key) for key, _label, _unit in COLUMNS]} for d in sorted(_DAYS or {}, reverse=True)]
    return {"keep_days": KEEP_DAYS, "columns": [{"key": k, "label": label, "unit": u} for k, label, u in COLUMNS], "days": rows}


def _reset_for_tests() -> None:
    global _DAYS, _TODAY, _NEW_DAY, _LAST_FLUSH, _DIRTY
    with _LOCK:
        _DAYS, _TODAY, _NEW_DAY, _LAST_FLUSH, _DIRTY = None, None, float("-inf"), float("-inf"), False
