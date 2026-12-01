"""The store condition every speed figure states, and the guard every bench harness runs first (row 566, R886).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. A drain harness left a 1.2M-article bench store with its bulk-build window open (``bulk_build``'s
``bulk_build_open`` marker) and 13 of its 14 droppable keyword indexes absent, and five speed figures were then
measured on it as if it were a healed store. R886: no speed figure goes into a release line, a PR body or a digest
unless the measurement states the store's condition, and every bench harness refuses to run on a store whose
droppable indexes are absent or whose window is open, unless the run is explicitly labelled an import-window
measurement.

WHAT IS STATED (:func:`store_condition`), read once at the start, never guessed:

* ``articles``: the article count;
* ``indexes_present`` / ``indexes_expected``: the droppable keyword indexes the models declare, and how many the store
  has (``bulk_build.droppable_indexes``, derived from the live metadata, so a new index is covered the day it lands);
* ``window``: ``closed``, or ``open`` with ``window_since`` (the marker's own time);
* ``text``: ``real`` or ``synthetic``, as the caller states it: nothing in a store says whether its text was generated,
  so the harness must be told, and ``unstated`` is refused like an open window;
* ``encrypted``: the file header (``connect.is_encrypted_file``): True, False, or None when it could not be read;
* ``writers``: other processes holding the store or its write-ahead log open, from ``/proc`` (Linux), or None where
  that cannot be read. A writer that runs beside a bench changes what it measures.

THE GUARD (:func:`require_measurable`) refuses with :class:`BenchStoreRefused`, naming every failed condition, unless
the indexes are all present, the window is closed and the text is stated; ``import_window=True`` lets an absent index
or an open window through, and the condition then says ``label: import-window state``, so the figure carries it.
:func:`store_line` is the one line a result file starts with. No path or name is ever part of it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

TEXT_KINDS = ("real", "synthetic")
IMPORT_WINDOW_LABEL = "import-window state"


class BenchStoreRefused(RuntimeError):
    """The store is not in the condition a speed figure may be taken on. ``reasons`` lists every failed check."""

    def __init__(self, reasons: list[str], condition: dict[str, Any]):
        self.reasons = list(reasons)
        self.condition = dict(condition)
        super().__init__(
            "refused: " + "; ".join(self.reasons)
            + " (rerun on a healed store, or label it an import-window measurement)"
        )


def other_writers(db_path: Path | str) -> int | None:
    """How many OTHER processes hold the store file or its ``-wal`` open, from ``/proc``; None where it cannot be read.

    Read-only: one ``readlink`` per open descriptor; a process whose descriptors cannot be listed is skipped."""
    proc = Path("/proc")
    if not proc.is_dir():
        return None
    try:
        target = os.path.realpath(db_path)
    except OSError:
        return None
    names = {target, target + "-wal"}
    me = os.getpid()
    seen = 0
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit() and int(p) != me]
    except OSError:
        return None
    for pid in pids:
        try:
            fds = os.listdir(proc / pid / "fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(proc / pid / "fd" / fd) in names:
                    seen += 1
                    break
            except OSError:
                continue
    return seen


def store_condition(session: Session, db_path: Path | str | None, *, text_kind: str | None) -> dict[str, Any]:
    """The store's condition as counts and tokens (the module docstring). Raises only when the store cannot be read."""
    from src.analytics import bulk_build

    expected = bulk_build.droppable_indexes()
    have = bulk_build._existing_indexes(session.connection())
    state = bulk_build.read_state(session)
    articles = int(session.execute(text("SELECT COUNT(*) FROM articles")).scalar() or 0)
    encrypted: bool | None = None
    writers: int | None = None
    if db_path is not None:
        from src.database.connect import is_encrypted_file

        encrypted = is_encrypted_file(db_path)
        writers = other_writers(db_path)
    return {
        "articles": articles,
        "indexes_expected": len(expected),
        "indexes_present": sum(1 for n in expected if n in have),
        "window": "closed" if state is None else "open",
        "window_since": None if state is None else state.get("since"),
        "text": text_kind if text_kind in TEXT_KINDS else "unstated",
        "encrypted": encrypted,
        "writers": writers,
    }


def require_measurable(condition: dict[str, Any], *, import_window: bool = False) -> dict[str, Any]:
    """``condition`` with its ``label``, or :class:`BenchStoreRefused` naming every failed check."""
    reasons: list[str] = []
    absent = condition["indexes_expected"] - condition["indexes_present"]
    if condition["text"] not in TEXT_KINDS:
        reasons.append("the text is not stated (real or synthetic)")
    if not import_window:
        if absent:
            reasons.append(f"{absent} of {condition['indexes_expected']} droppable keyword indexes are absent")
        if condition["window"] != "closed":
            reasons.append("the bulk-build window is open")
    if condition.get("writers"):
        reasons.append(f"{condition['writers']} other process(es) hold the store open")
    if reasons:
        raise BenchStoreRefused(reasons, condition)
    healed = not absent and condition["window"] == "closed"
    return {**condition, "label": "healed" if healed else IMPORT_WINDOW_LABEL}


def store_line(condition: dict[str, Any]) -> str:
    """The one line a result file starts with: every stated condition, no path, no name."""
    enc = {True: "encrypted", False: "plaintext", None: "encryption not read"}[condition.get("encrypted")]
    wr = condition.get("writers")
    writers = "writers not read" if wr is None else ("no other writer" if wr == 0 else f"{wr} other writer(s)")
    window = "window closed" if condition["window"] == "closed" else f"window open since {condition.get('window_since')}"
    label = condition.get("label") or "unchecked"
    return (
        f"STORE: {condition['articles']} articles; {condition['text']} text; {enc}; "
        f"droppable keyword indexes {condition['indexes_present']} of {condition['indexes_expected']} present; "
        f"{window}; {writers}; {label.upper() if label == IMPORT_WINDOW_LABEL else label}"
    )
