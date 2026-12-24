"""Fill in the country and city an import or a re-index left out of the keyword mentions (audit R-COUNTRY, 2026-12-24).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY. A keyword mention's ``country`` and ``city`` are copies of its SOURCE's country and city, so the per-country
trends, the Insights map, the map's country panel and the bulletin read one table. Collection wrote them; until 0.7.0 a
re-index, the backfill and an import wrote the article's own country instead, which collection never sets, so they stored
NULL and those articles left every per-country figure. The writers now share one rule (``store.mention_country``,
``store.source_city``); this fills the rows written before.

WHAT IT DOES. Walks the mentions by id, in windows of one short transaction each under the single-writer gate, and copies
the source's country (and city) onto the rows that have none. It never changes a value that is there, an article, a text, a
hash or an engine stamp, and it re-analyses nothing. A mention whose source has no country stays without one and is counted.

RESUMABLE. The walk's position and its counts are committed in the same transaction as the window they describe
(``derived_meta``), so a stop, a crash or a restart goes on from there and counts nothing twice. Run again after it
finished, it starts over; on a repaired library it finds nothing to fill.

WHEN. Only when the person presses the button: a library of two million articles holds about 170 million mentions, which is
minutes of disk work, not something to start unasked. It does not start while an import, the analysis an import left to do,
a re-index or another writer job is using the library, and it stops at the next window when an import takes the machine.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.engine import Connection, Engine

from src.database.writer import write_lock
from src.jobs.background import BackgroundJob, Framed, JobContext, register_job
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

KIND = "mention-places"
LABEL = "Filling in missing countries"
#: The ``derived_meta`` key of the walk's position and counts.
STATE_KEY = "mention_places:repair"

#: Mention ids per window: the first one, and the bounds the measured time moves it between.
FIRST_WINDOW = 20_000
MIN_WINDOW = 2_000
MAX_WINDOW = 400_000
#: How long one window should hold the writer gate, and the share of it the walk then leaves the gate free for other writers.
HOLD_TARGET_S = 0.4
_REST = 0.25

#: A share, never a count: the walk is over row ids, and a library indexed again has gaps in them.
FRAME_CHECKED = "Checked so far: {percent}%"

_PLACE = "temp.oo_source_place"


# ------------------------------------------------------------------------------------------------------------ the state


def read_state(conn: Connection) -> dict[str, Any] | None:
    """The stored walk, or ``None`` when none was started here (or its record cannot be read: it then starts from the beginning,
    which fills nothing twice)."""
    row = conn.exec_driver_sql("SELECT value FROM derived_meta WHERE key = ?", (STATE_KEY,)).fetchone()
    try:
        st = json.loads(row[0]) if row is not None else None
        if not isinstance(st, dict):
            return None
        out = {k: int(st[k]) for k in ("cursor", "end", "countries", "cities", "no_country")}
        at = st["finished_at"]
        sound = min(out.values()) >= 0 and out["cursor"] <= out["end"] < 2**62 and (at is None or isinstance(at, str))
        return {**out, "finished_at": at} if sound else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _fresh(end: int) -> dict[str, Any]:
    return {"cursor": 0, "end": int(end), "countries": 0, "cities": 0, "no_country": 0, "finished_at": None}


def _write_state(conn: Connection, st: dict[str, Any]) -> None:
    conn.exec_driver_sql(
        "INSERT INTO derived_meta (key, value, updated_at) VALUES (?, ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (STATE_KEY, json.dumps(st), datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")),
    )


# ------------------------------------------------------------------------------------------------------------- the walk


def _source_places(conn: Connection) -> list[tuple[int, str | None, str | None]]:
    """Each source that has a country or a city to give: by the writers' own rule, in the country form this store keeps."""
    from src.analytics.store import city_text, mention_country
    from src.database.country_form import CountryCode

    kind = CountryCode()
    rows = []
    for sid, country, city in conn.exec_driver_sql(
        "SELECT s.id, s.country, m.city FROM sources s LEFT JOIN source_metadata m ON m.source_id = s.id"
    ):
        known = kind.process_result_value(country, conn.dialect) if isinstance(country, str) else None
        code = kind.process_bind_param(mention_country(known, None), conn.dialect)
        if code or city_text(city):
            rows.append((int(sid), code, city_text(city)))
    return rows


def _load_places(conn: Connection) -> None:
    """``temp.oo_source_place``: ``_source_places`` as a temporary table (memory only: every connection of the app sets
    ``temp_store=MEMORY``), probed by its key per mention. Read once per run: a source edited while it walks counts at the next."""
    rows = _source_places(conn)
    conn.exec_driver_sql(f"DROP TABLE IF EXISTS {_PLACE}")
    conn.exec_driver_sql(f"CREATE TEMP TABLE {_PLACE.split('.')[1]} (id INTEGER PRIMARY KEY, country TEXT, city TEXT)")
    if rows:
        conn.exec_driver_sql(f"INSERT INTO {_PLACE} (id, country, city) VALUES (?, ?, ?)", rows)  # nosec B608 # a constant


#: The mention's source: its own copy, or its article's for a row written before the mention carried one.
_SOURCE = "COALESCE(source_id, (SELECT a.source_id FROM articles a WHERE a.id = article_id))"

_MISSING_SQL = (
    "SELECT COALESCE(SUM(country IS NULL), 0), COALESCE(SUM(city IS NULL), 0) FROM keyword_mentions_all WHERE id > ? AND id <= ?"
)

_FILL_SQL = (
    "UPDATE keyword_mentions AS m SET"  # nosec B608 # module constants only
    f" country = COALESCE(country, (SELECT p.country FROM {_PLACE} p WHERE p.id = {_SOURCE})),"
    # A city only beside its own source's country: a source that moved country since must not give an old mention its new city.
    f" city = COALESCE(city, (SELECT p.city FROM {_PLACE} p WHERE p.id = {_SOURCE}"
    " AND (m.country IS NULL OR p.country = m.country)))"
    " WHERE id > ? AND id <= ? AND (country IS NULL OR city IS NULL)"
    f" AND EXISTS (SELECT 1 FROM {_PLACE} p WHERE p.id = {_SOURCE}"
    " AND ((m.country IS NULL AND p.country IS NOT NULL) OR (m.city IS NULL AND p.city IS NOT NULL"
    " AND (m.country IS NULL OR p.country = m.country))))"
)


def _window(conn: Connection, st: dict[str, Any], hi: int, most: int) -> dict[str, Any]:
    """One window ``(cursor, hi]``: fill it and store the new position, in one transaction the caller opened. Cut shorter when
    more than ``most`` values are missing in it: the walk leaves a filled stretch with a window grown on rows it only read."""
    span = (int(st["cursor"]), hi)
    before = conn.exec_driver_sql(_MISSING_SQL, span).one()
    if max(before) > most and hi - span[0] > MIN_WINDOW:
        hi = span[0] + max(MIN_WINDOW, (hi - span[0]) * most // max(before))
        span = (span[0], hi)
        before = conn.exec_driver_sql(_MISSING_SQL, span).one()
    after = before
    if before[0] or before[1]:
        conn.exec_driver_sql(_FILL_SQL, span)
        after = conn.exec_driver_sql(_MISSING_SQL, span).one()
    out = {
        **st, "cursor": hi,
        "countries": st["countries"] + int(before[0]) - int(after[0]),
        "cities": st["cities"] + int(before[1]) - int(after[1]),
        "no_country": st["no_country"] + int(after[0]),
    }
    if hi >= st["end"]:
        out["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    _write_state(conn, out)
    return out


def _end_read(conn: Connection) -> None:
    if conn.in_transaction():
        conn.commit()


#: The leases of an import and of the analysis that finishes it. Not every lease: the collector's own passes take some.
_IMPORT_LEASES = frozenset({"newsletter-import", "reindex", "reindex-resume"})


def _taken() -> str | None:
    """Why the walk must not start and must not go on: an import of any kind (the queue's, a single file's, a newsletter's), its
    analysis or a re-index is at work, or the storage guard holds writes back. Unknown is treated as taken."""
    from src.jobs.background import an_import_holds
    from src.jobs.insights_backlog import machine_taken_reason

    why = machine_taken_reason()
    if why:
        return why
    if an_import_holds():
        return "import_running"
    try:
        from src.analytics.reindex_job import get_reindex_manager
        from src.database.corpus_lease import active_leases

        if (get_reindex_manager().status() or {}).get("state") == "running" or _IMPORT_LEASES & set(active_leases()):
            return "reindex_running"
    except Exception:  # noqa: BLE001 - cannot tell
        return "reindex_unreadable"
    return None


def fill_missing_places(engine: Engine, ctx: JobContext | None = None) -> dict[str, Any]:
    """Walk the mentions from the stored position to the end. ``ended``: ``filled`` (the whole library was read), ``stopping``, or
    the reason the walk gave way (its position kept)."""
    with engine.connect() as conn:
        st = read_state(conn)
        top = int(conn.exec_driver_sql("SELECT COALESCE(MAX(id), 0) FROM keyword_mentions_all").scalar() or 0)
        if st is None or st["finished_at"]:
            st = _fresh(top)
        st["end"] = max(int(st["cursor"]), min(int(st["end"]), top))
        filled_before = st["countries"] + st["cities"]
        _load_places(conn)
        _end_read(conn)
        ended = "filled"
        size = most = FIRST_WINDOW
        try:
            while not st["finished_at"]:
                if ctx is not None and ctx.stopping:
                    ended = "stopping"
                    break
                taken = _taken()
                if taken:
                    ended = taken
                    break
                hi, was = min(st["end"], int(st["cursor"]) + size), st
                with write_lock(), conn.begin():
                    t0 = time.monotonic()
                    st = _window(conn, st, hi, most)
                took = time.monotonic() - t0
                filled = max(st["countries"] - was["countries"], st["cities"] - was["cities"])
                if filled:
                    most = max(MIN_WINDOW, min(MAX_WINDOW, 2 * most, max(most // 2, int(filled * HOLD_TARGET_S / max(took, 1e-3)))))
                if ctx is not None:
                    share = 100 if st["finished_at"] else min(99, 100 * int(st["cursor"]) // max(1, int(st["end"])))
                    ctx.set_progress(done=share, total=100, detail=Framed(FRAME_CHECKED.format(percent=share), FRAME_CHECKED, percent=share))
                # At most twice the last window, so one served from the cache cannot open the next one far past the target.
                size = max(MIN_WINDOW, min(MAX_WINDOW, 2 * size, int(size * HOLD_TARGET_S / max(took, 1e-3))))
                if not st["finished_at"]:
                    time.sleep(min(took, HOLD_TARGET_S) * _REST)
        finally:
            _end_read(conn)
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {_PLACE}")
            _end_read(conn)
            with _check_lock:
                _checked["bind"] = None  # what was missing before this run says nothing about now
            if st["countries"] + st["cities"] != filled_before:
                _refresh_readers()
    return {"ended": ended, **st}


def _refresh_readers() -> None:
    """The answers computed before the fill: the served payloads are dropped and the map's per-country rollup is built again.
    Not the corpus epoch: it would also throw away the per-day counts and the keyword rollup, which hold no country."""
    try:
        from src.analytics import map_serve
        from src.api import served_cache

        served_cache.invalidate()
        map_serve.places_changed()
    except Exception as exc:  # noqa: BLE001 - they expire by themselves (two minutes; the rollup's hourly backstop)
        log_failure(_LOG, "missing countries: the answers computed before could not be dropped", exc, level=logging.WARNING)


# -------------------------------------------------------------------------------------------------------- is it needed


#: How much the check reads: the first mentions without a country, a few articles of each import, and short runs of ids spread
#: over the table.
_CHECK_FIRST = 20_000
_CHECK_BATCHES = 400
_CHECK_RUNS = 64
_CHECK_RUN_ROWS = 200

#: The index is NAMED: with few distinct countries the planner prefers a scan, and on a library with nothing missing a scan reads
#: every mention before it can say so. The table itself, because a view takes no index hint.
FIRST_MISSING_SQL = (
    "SELECT DISTINCT source_id FROM"
    " (SELECT source_id FROM keyword_mentions INDEXED BY ix_mention_country WHERE country IS NULL LIMIT ?)"
)
_OF_ARTICLE_SQL = "SELECT DISTINCT source_id FROM keyword_mentions_all WHERE article_id = ? AND country IS NULL"
_RUN_SQL = "SELECT DISTINCT source_id FROM keyword_mentions_all WHERE id > ? AND id <= ? AND country IS NULL"


def _has_index(conn: Connection, name: str) -> bool:
    """The bulk index build after a large import takes some of them away for a while, also across a restart."""
    return conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", (name,)).first() is not None


def _import_samples(conn: Connection) -> Iterator[int]:
    """The first, a middle and the last article of each of the newest imports, by the record each import keeps of its rows."""
    edge = "SELECT row_id FROM merged_rows WHERE batch_id = ? AND table_name = 'articles' AND row_id >= ? ORDER BY row_id {} LIMIT 1"
    for (batch,) in conn.exec_driver_sql("SELECT id FROM merge_batches ORDER BY id DESC LIMIT ?", (_CHECK_BATCHES,)).fetchall():
        first = conn.exec_driver_sql(edge.format("ASC"), (batch, 0)).scalar()
        if first is None:
            continue
        last = int(conn.exec_driver_sql(edge.format("DESC"), (batch, 0)).scalar() or first)
        middle = int(conn.exec_driver_sql(edge.format("ASC"), (batch, (int(first) + last) // 2)).scalar() or first)
        yield from {int(first), middle, last}


def missing_found(conn: Connection) -> bool:
    """Whether a mention without a country, of a source that has one, turns up in a bounded read (tens of thousands of rows
    whatever the library's size). It can miss a small stretch left by a re-index that was cut short; an import is met by its own
    record."""
    placed = {sid for sid, country, _city in _source_places(conn) if country}
    if not placed:
        return False

    def hit(sql: str, args: tuple[int, ...]) -> bool:
        return any(r[0] in placed for r in conn.exec_driver_sql(sql, args))

    if _has_index(conn, "ix_mention_country") and hit(FIRST_MISSING_SQL, (_CHECK_FIRST,)):
        return True
    top = int(conn.exec_driver_sql("SELECT COALESCE(MAX(id), 0) FROM keyword_mentions_all").scalar() or 0)
    if any(hit(_RUN_SQL, (lo, lo + _CHECK_RUN_ROWS)) for lo in (top * i // _CHECK_RUNS for i in range(_CHECK_RUNS))):
        return True
    return _has_index(conn, "ix_mention_article") and any(hit(_OF_ARTICLE_SQL, (a,)) for a in _import_samples(conn))


_CHECK_TTL_S = 600.0
_check_lock = threading.Lock()
_checked: dict[str, Any] = {"bind": None, "at": 0.0, "found": False}


def _needed(conn: Connection, st: dict[str, Any] | None) -> bool:
    if st is not None and not st["finished_at"]:
        return True  # begun and not finished: offered until it is
    now = time.monotonic()
    with _check_lock:
        if _checked["bind"] is conn.engine and now - _checked["at"] < _CHECK_TTL_S:
            return bool(_checked["found"])
    found = missing_found(conn)
    with _check_lock:
        _checked.update(bind=conn.engine, at=now, found=found)
    return found


def status(conn: Connection, *, offer: bool = False) -> dict[str, Any]:
    """The job, the stored walk and whether anything is missing. Reads only. With ``offer``: also whether the fill could start
    now, asked only when something is missing (it reads what the imports still owe)."""
    st = read_state(conn)
    out = {**JOB.status(), "walk": st, "needed": _needed(conn, st)}
    if offer:
        out["offer"] = bool(out["needed"]) and not out["running"] and busy_reason() is None
    return out


# ------------------------------------------------------------------------------------------------------------- the job


def _worker(ctx: JobContext, *, engine: Engine | None = None) -> dict[str, Any]:
    if engine is None:
        from src.database import session as _session

        engine = _session.engine
    return fill_missing_places(engine, ctx)


JOB = register_job(BackgroundJob(KIND, LABEL, _worker, is_writer=True, cancellable=True))


def busy_reason() -> str | None:
    """Why the fill must not start now (``None`` when it may). The analysis an import still owes counts: until it has run, the
    import is not finished. Unknown is treated as busy."""
    from src.backup.merge import reindex_backlog
    from src.jobs import insights_backlog

    why = _taken() or insights_backlog.busy_reason_for(KIND)
    if why:
        return why
    owed = reindex_backlog()
    if not owed.get("available"):
        return "import_analysis_unreadable"
    return "import_analysis_pending" if int(owed.get("articles_pending") or 0) > 0 else None


def start(engine: Engine | None = None) -> dict[str, Any]:
    """The button: start (or go on with) the fill. ``started`` False with a ``reason`` when it runs already or must wait."""
    if JOB.status().get("running"):
        return {"started": False, "reason": "running"}
    why = busy_reason()
    if why:
        return {"started": False, "reason": why}
    try:
        JOB.start_for_operator(**({"engine": engine} if engine is not None else {}))
    except RuntimeError:
        return {"started": False, "reason": "running"}
    return {"started": True, "reason": None}
