"""The live statistics by day: each counter's total and its highest minute, for the last ninety days.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Asked by the maintainer on 2026-12-27 (R1256): a small daily history of the numbers, on disk.

WHAT IT KEEPS. ``live_stats_days.json`` in the data folder: per calendar day of this computer, and per counter of
:mod:`src.monitoring.live_stats` and :mod:`src.monitoring.live_ai`, two whole numbers: how much that day, and the highest 60
seconds of it (0: not measured, as for the rows of an import). No name, no title, no address, no model.

  * BOUNDED: the last :data:`KEEP_DAYS` days of the calendar, whether or not the app ran in them (see :func:`_kept`); each about thirty pairs of numbers, a hundred
    kilobytes at most.
  * TWO OF THE APP ON ONE FOLDER both count: each adds what it counted to what the file then holds, under the file's lock.
    The table shows the other's counts from this one's next write.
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
import stat
import threading
import time
from typing import Any

from src.monitoring import live_stats as ls
from src.paths import DataFolderErased, data_dir, refuse_if_erased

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

_LOCK = threading.Lock()  # the days in memory
_DAYS: dict[str, dict[str, list[int]]] | None = None  # as the file had them at the last look, with _NEW in them; None: not read yet
_NEW: dict[str, dict[str, list[int]]] = {}  # counted here and not in the file yet
_TODAY: str | None = None
_NEW_DAY = float("-inf")  # when midnight was noticed
_LAST_FLUSH = float("-inf")
_MOST_BYTES = 4 * 1024 * 1024  # forty times the fullest file: a larger one is none of the app's


def _path():
    return data_dir() / "live_stats_days.json"


def _today() -> str:
    return datetime.date.today().isoformat()


def _read() -> dict[str, dict[str, list[int]]]:
    """The days of the file, without what is not a day, a counter or a pair of whole numbers. No file, or one that is no JSON of
    this build, is no history. A file that is there and cannot be read now raises ``OSError``: it is not written over."""
    path = _path()
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MOST_BYTES:  # a pipe would never answer
            return {}
        got = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    days = got.get("days") if isinstance(got, dict) and got.get("schema") == _SCHEMA else None
    out: dict[str, dict[str, list[int]]] = {}
    known = {*ls._RATES, "import_articles", "import_keywords"}
    for day, cells in days.items() if isinstance(days, dict) else ():
        if _is_day(day) and isinstance(cells, dict):
            out[day] = {k: v for k, v in cells.items() if k in known and isinstance(v, list) and len(v) == 2 and all(map(_whole, v))}
    return out


def _span() -> tuple[str, str]:
    """The first and the last day of the table: ninety days to today, and tomorrow (a computer that travels west)."""
    today = datetime.date.fromisoformat(_today())
    return (today - datetime.timedelta(days=KEEP_DAYS - 1)).isoformat(), (today + datetime.timedelta(days=1)).isoformat()


def _kept(days: dict[str, dict[str, list[int]]]) -> dict[str, dict[str, list[int]]]:
    """The days the file goes on with. A clock that is wrong once must not empty it: older days go only in a write that has a
    count of today in it, and days dated ahead of the clock stay (the ninety nearest), out of the table until their time."""
    first, last = _span()
    old = [] if _today() in days else [day for day in days if day < first]
    ahead = sorted(day for day in days if day > last)[:KEEP_DAYS]
    return {day: days[day] for day in sorted([*old, *(d for d in days if first <= d <= last), *ahead])}


def _is_day(text: str) -> bool:
    try:
        return datetime.date.fromisoformat(text).isoformat() == text
    except ValueError:
        return False


def _whole(n: Any) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and 0 <= n < 2**53


def _collect(day: str) -> None:
    """Move what was counted since the last call into ``day``. Holds ``_LOCK``."""
    global _DAYS
    if _DAYS is None:
        _DAYS = _read()
    for key, (n, peak) in ls.take().items():
        if n:
            here = _DAYS.setdefault(day, {}).setdefault(key, [0, 0])
            _add(here, n, peak)
            new = _NEW.setdefault(day, {}).setdefault(key, [0, 0])
            new[0], new[1] = new[0] + n, max(new[1], min(here[0], peak))


def _add(cell: list[int], n: int, peak: int) -> None:
    cell[0] += n
    cell[1] = min(cell[0], max(cell[1], peak))  # after midnight the 60 seconds still hold what came before it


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
    global _DAYS, _LAST_FLUSH
    from src.safety.file_lock import atomic_replace, file_lock

    with _LOCK:
        _LAST_FLUSH = time.monotonic()
        try:
            _collect(_TODAY or _today())
            if not _NEW:
                return
            path = _path()
            with file_lock(path):
                held = _read()
                for day, cells in _NEW.items():
                    for key, (n, peak) in cells.items():
                        _add(held.setdefault(day, {}).setdefault(key, [0, 0]), n, peak)
                held = _kept(held)
                atomic_replace(path, json.dumps({"schema": _SCHEMA, "days": held}, separators=(",", ":")), fsync=False,
                               sweep_every_s=300.0)
            _DAYS = held
            _NEW.clear()
        except Exception as exc:  # noqa: BLE001 - see above
            _LOG.debug("live statistics: the daily file was not written (%s)", type(exc).__name__, exc_info=False)


def days() -> dict[str, Any]:
    """The table: the newest day first, each cell the day's total and its highest minute, ``None`` where nothing was counted.
    Raises ``OSError`` once the folder was erased: what it held is gone from here too."""
    global _DAYS
    with _LOCK:
        try:
            refuse_if_erased(_path())
        except DataFolderErased:
            _DAYS = None
            _NEW.clear()
            raise
        _collect(_TODAY or _today())
        first, last = _span()
        rows = [{"day": d, "cells": [cells.get(key) for key, _label, _unit in COLUMNS]}
                for d, cells in sorted((_DAYS or {}).items(), reverse=True) if first <= d <= last]
    return {"keep_days": KEEP_DAYS, "columns": [{"key": k, "label": label, "unit": u} for k, label, u in COLUMNS], "days": rows}


def _reset_for_tests() -> None:
    global _DAYS, _TODAY, _NEW_DAY, _LAST_FLUSH
    with _LOCK:
        _DAYS, _TODAY, _NEW_DAY, _LAST_FLUSH = None, None, float("-inf"), float("-inf")
        _NEW.clear()
