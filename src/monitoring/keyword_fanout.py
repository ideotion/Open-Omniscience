"""How many keyword rows share one normalized term, as counts only (row 531, R870, 2026-11-29).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. A keyword is stored once per (normalized term, language, entity kind, ...), so one term can own several rows. How
many, on the user's real corpus, sizes a planned change to how the keyword tables are read (row 514, cut D): a read keyed
by the term touches every row the term owns. The distribution is the number that decides it, and only the operator's
machine holds it.

WHAT IT CARRIES (R870, counts only). For keywords grouped by ``normalized_term``: the number of terms and of rows; the
50th, 90th and 99th percentile and the largest number of rows one term owns; and the same percentiles with each term
weighted by its mentions (the summed ``mention_count`` of its rows, so a term read often counts for more). NEVER a term,
an id, a language or a source: the query returns only counts per term, grouped again into a histogram inside
SQLite, so no term ever reaches Python.

HOW IT READS. ONE aggregate statement on the read session, under a statement deadline and the memory guard; nothing is
written and the writer is never held. It walks the table in row order (``NOT INDEXED``): through the term index each row's
counter would be a random lookup, measured 16.4 s against 2.2 s on 3 M rows with a small cache. Inside the Diagnostics
archive the archive's own deadline for the member governs; the Field data route sets its own. Every keyword row is
counted: there is no sample. Not read while an import runs, nor when the import queue's state cannot be read (R870); the
weighted figures are said to come from counters that are being reconciled when a counter deferral is open, because those
counters lag the mentions until the drain's reconcile ends it.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database.maintenance import MemoryShort, StatementTimeout, statement_deadline
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

KEYWORD_FANOUT_SCHEMA = "oo-keyword-fanout-1"
_PERCENTILES = (50, 90, 99)

#: Rows per term with each term's summed mention counter, grouped again by that count: both histograms the percentiles are
#: read from, in one walk of the table. Only counts leave SQLite.
_HIST_SQL = text(
    "SELECT n, COUNT(*), SUM(w) FROM (SELECT COUNT(*) AS n, SUM(COALESCE(mention_count, 0)) AS w "
    "FROM keywords NOT INDEXED GROUP BY normalized_term) GROUP BY n"
)

_METHOD = (
    "Keyword rows grouped by their normalized term: each term's row count, then those counts grouped again inside the "
    "database, so only counts are read. Percentiles are nearest-rank over the terms (rows_per_term) or over the terms' "
    "mentions (rows_per_term_by_mentions: a term weighs its rows' summed mention counters). Every keyword row is "
    "counted, none sampled; rows with no mention still count as rows and weigh nothing."
)


def nearest_rank(hist: dict[int, int], q: int) -> int | None:
    """The smallest count whose cumulative weight reaches ``q`` percent of the total (nearest rank), or ``None`` when
    the histogram weighs nothing. ``hist`` maps a rows-per-term count to the weight of the terms that have it. Pure."""
    total = sum(w for w in hist.values() if w > 0)
    if total <= 0:
        return None
    need = total * q / 100
    seen = 0
    for n in sorted(hist):
        seen += max(0, hist[n])
        if seen >= need:
            return n
    return max(hist)


def _percentiles(hist: dict[int, int]) -> dict[str, int | None]:
    out: dict[str, int | None] = {f"p{q}": nearest_rank(hist, q) for q in _PERCENTILES}
    out["max"] = max((n for n, w in hist.items() if w > 0), default=None)
    return out


def _import_running() -> bool | None:
    """Whether an import is running; ``None`` when the queue's state cannot be read (read as "not now")."""
    try:
        from src.backup.import_queue import get_import_queue

        return get_import_queue().status().get("state") == "running"
    except Exception as exc:  # noqa: BLE001 - an unreadable state is never taken as "no import"
        log_failure(_LOG, "keyword fan-out: the import queue's state could not be read", exc)
        return None


def keyword_fanout(
    db: Session, *, import_running: bool | None = None, deadline_s: float | None = None
) -> dict[str, Any]:
    """The fan-out line (see the module docstring). A cut read says why; it is never ``0``.

    ``deadline_s`` (the route's): this call sets its own statement deadline and reports a cut as ``not_read``. ``None``
    (the archive's member): the caller's deadline governs and a cut is the caller's to record."""
    out: dict[str, Any] = {"schema": KEYWORD_FANOUT_SCHEMA, "method": _METHOD, "sample": "every keyword row"}
    running = _import_running() if import_running is None else import_running
    if running is None:
        out["not_read"] = "import_state_unknown"
        return out
    if running:
        out["not_read"] = "import_running"
        return out
    if deadline_s is None:
        rows = db.execute(_HIST_SQL).all()
    else:
        try:
            with statement_deadline(db, deadline_s):
                rows = db.execute(_HIST_SQL).all()
        except StatementTimeout as exc:
            out["not_read"] = "memory_guard" if isinstance(exc, MemoryShort) else "statement_deadline"
            return out
    hist = {int(n): int(c) for n, c, _w in rows}
    weighted = {int(n): int(w or 0) for n, _c, w in rows}
    out["terms"] = sum(hist.values())
    out["rows"] = sum(n * c for n, c in hist.items())
    out["rows_per_term"] = _percentiles(hist)
    out["mentions"] = sum(weighted.values())
    out["rows_per_term_by_mentions"] = _percentiles(weighted)
    try:
        from src.analytics.counter_deferral import deferral_open_since

        out["mention_counters"] = "being_reconciled" if deferral_open_since(db) else "maintained"
    except Exception as exc:  # noqa: BLE001 - the marker's state is a note on the figures, never a reason to drop them
        log_failure(_LOG, "keyword fan-out: the counter deferral marker could not be read", exc)
        out["mention_counters"] = "could_not_check"
    return out
