"""In-memory serve for the per-country map-coverage aggregation (D4, scaling 5A-bis).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The live ``/api/insights/map-coverage`` query (:func:`queries.source_country_counts`)
re-scans the articles + keyword_mentions tables on EVERY read. The ``source_coverage``
rollup (:mod:`src.analytics.columnar`, D4) is built + parity-tested but was dormant. This
module serves it, mirroring :mod:`src.analytics.rollup_serve` (the keyword_daily serve) — a
ONE process-lifetime in-memory DuckDB rollup, built once in the background, read under a
lock.

AUTOMATIC by default since P1.11 (SCALE_ROADMAP 2026-07-09): the 12:14 field logs made the
map/ring country GROUP BY the #1 slow query — **748 s total, ~150 s/call, max 211 s** on
the live 3.06 M-keyword / 20.9 M-mention corpus — while this serve sat dormant behind its
opt-in flag. Like rollup_serve it now turns itself ON whenever the columnar extra (duckdb)
is installed; ``OO_COLUMNAR_MAP_SERVE`` remains a deployment override (``0`` forces off,
``1`` forces on).

SAFE BY CONSTRUCTION (the same guarantees as rollup_serve):
  * every serve is wrapped — ANY miss/error returns ``None`` and the caller falls back to
    the IDENTICAL live query, so it can never break the map;
  * the build runs in a BACKGROUND thread; until the first build lands, serves fall back;
  * the shared DuckDB connection is lock-guarded (not thread-safe); the build works on its
    OWN connection and swaps it atomically;
  * BIND-AWARE (#572): it only answers for the SAME database the rollup was built over — a
    session on another engine (a test fixture, any ad-hoc connection) falls back to live;
  * numbers are the SAME the live query returns (both derive from the same GROUP BY; the
    unlocated per-language donut is computed live so the payload is byte-identical), with a
    ``basis`` disclosure stating the source + as-of.

In-memory only (never a plaintext file). The canonical SQLCipher store stays the source of
truth; a cold/missing rollup means the seam falls back to the live query.
"""

from __future__ import annotations

import logging
import os
import threading
import time

from sqlalchemy.orm import Session

from src.monitoring.secret_scrub import log_failure
from src.shared import tri_state

_LOG = logging.getLogger(__name__)

# Guards the SHARED served connection; the build holds it only for the instant swap.
_LOCK = threading.Lock()
# Ensures at most ONE background build runs at a time.
_BUILD_LOCK = threading.Lock()
_STATE: dict = {
    "con": None,
    # The served connection's DuckDB offload folder (``rollup_serve._spill_setting``): ``None`` when it has none.
    "spill": None,
    "built_at": 0.0,
    "rows": 0,
    "bind": None,
    # P1.10 change gate (mirrors rollup_serve): the serve_gate.change_token the current
    # build reflects, whether a newer corpus state was DETECTED, and the last cheap check.
    "token": None,
    "pending": False,
    "checked_at": 0.0,
    # S6.1 (2026-09-03): the last DECLINED build and why, so a skip is visible in the
    # status rather than reading as a build that simply never happened.
    "last_skip": None,
    # Raised by ``places_changed``: a build that began before it read the old countries and must not settle the change.
    "places": 0,
    # Set by it until a build that read the new countries is in. The old one serves meanwhile and says so (``basis``: ``stale``), as
    # for any newer state: the live query can take minutes on a large library, and an import can hold the build back for hours.
    "old_places": False,
}

# P1.10: the old TTL is now the MINIMUM interval between rebuilds (bounds churn while the
# corpus changes continuously during collection; same env var + default as before).
_MIN_REBUILD_S = int(os.getenv("OO_COLUMNAR_MAP_SERVE_TTL_S", "900"))  # 15 min default
# The LONG backstop: rebuild even with an unchanged token after this long — bounds the
# change classes the cheap token cannot see (source-country edits, sentiment backfills).
_BACKSTOP_S = int(os.getenv("OO_COLUMNAR_MAP_SERVE_BACKSTOP_S", "3600"))  # 1 h default
# Throttle for the cheap token check itself (4 index-only queries), per serve path.
_CHECK_EVERY_S = 30.0


def serve_mode() -> str:
    """How the serve is decided: 'forced-on'/'forced-off' via OO_COLUMNAR_MAP_SERVE, else
    'auto' (the default — on whenever the columnar extra is installed). Mirrors
    :func:`rollup_serve.serve_mode`."""
    return tri_state("OO_COLUMNAR_MAP_SERVE")


def serve_enabled() -> bool:
    """AUTOMATIC by default (P1.11, flipped 2026-07-09 on the 12:14 field measurement:
    the map/ring country GROUP BY was the #1 slow query at ~150 s/call with this serve
    dormant behind its opt-in flag).

    On whenever the columnar extra (duckdb) is available — the same tri-state as
    rollup_serve: ``OO_COLUMNAR_MAP_SERVE=0`` forces off, ``=1`` forces on, unset = auto.
    SAFE by construction: any miss falls back to the identical live query, the rollup
    builds in a background thread, and the bind-aware guard (#572) never answers for a
    database it was not built over."""
    if serve_mode() == "forced-off":
        return False
    from src.analytics import columnar

    # ``OO_COLUMNAR=0`` switches the engine off (``columnar.open_store`` answers "off"); a serve that stayed enabled would spawn a build thread
    # per kick that can only find no connection, and report itself enabled beside a rollup that can never exist.
    return columnar.duckdb_available() and os.getenv("OO_COLUMNAR") != "0"


def status() -> dict:
    """Honest state of the served map rollup (for diagnostics). No score."""
    with _LOCK:
        con = _STATE["con"]
        built_at = _STATE["built_at"]
        rows = _STATE["rows"]
        pending = _STATE["pending"]
        last_skip = _STATE["last_skip"]
    return {
        "enabled": serve_enabled(),
        "mode": serve_mode(),  # auto | forced-on | forced-off
        "built": con is not None,
        "built_at": (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(built_at)) if built_at else None
        ),
        "source_coverage_rows": rows,
        "building": _BUILD_LOCK.locked(),
        # P1.10 change gate: rebuild on CHANGE (epoch / id tails), not on a timer.
        "refresh": "change-gated",
        "change_pending": pending,
        "min_rebuild_s": _MIN_REBUILD_S,
        "backstop_s": _BACKSTOP_S,
        "last_skip": last_skip,
    }


def _build_and_swap() -> None:
    """Build a FRESH in-memory source_coverage rollup on its own session/connection, swap.

    S6.1 (2026-09-03): declines while an exclusive operation owns the machine. This build
    is kicked from a SERVE, so it never met the collection pause an exclusive window
    applies -- the same gap the sibling keyword rollup had. Skipping leaves the previous
    rollup serving with ``change_pending`` true, so the next check retries, and the serve
    falls back to live queries: a declined build costs latency, never an answer.
    """
    again = False
    try:
        from src.analytics import columnar, serve_gate
        from src.api import boot_sequence
        from src.database.session import session_scope

        skip = serve_gate.exclusive_verdict() or boot_sequence.heavy_step_verdict()
        if skip is not None:
            with _LOCK:
                _STATE["last_skip"] = skip
            _LOG.info("map serve: build skipped (%s)", skip.get("reason"))
            return

        # In-memory, so no store file; DuckDB's offload follows the keyword rollup's rule (none for an encrypted corpus,
        # a per-connection folder under the data directory for a plaintext one), never its default ``.tmp`` beside the
        # working directory, which it writes in plaintext whatever the corpus (OPEN_QUEUE, the rollup memory fix (1)).
        from src.analytics import rollup_serve

        if rollup_serve._on_frozen_drive(True):
            # Row 390: the data folder's drive is not the marked one: a build would read the other drive's library.
            with _LOCK:
                _STATE["pending"] = True
            _LOG.info("map serve: the data drive is not the marked one; not built")
            return
        spill = rollup_serve._spill_setting()
        con = None
        served = False
        try:
            con = columnar.connect(passphrase=None, spill=spill)
            if con is None:
                return
            with session_scope() as s:
                # Token BEFORE the build (conservative: rows landing DURING the build compare
                # "changed" next check -> one extra rebuild, never a silently-missed one).
                with _LOCK:
                    places = _STATE["places"]
                token = serve_gate.change_token(s, articles=True, sources=True)
                columnar.build_source_coverage(con, s)
                rows = con.execute("SELECT COUNT(*) FROM source_coverage").fetchone()[0]
                built_bind = s.get_bind()  # the DB this rollup reflects (the process store)
            if spill and rollup_serve._corpus_encrypted():
                # The library was encrypted while this build ran: its offload folder holds plaintext derived data, so it is not
                # served (closed and removed below) and the next check builds again with no offload.
                with _LOCK:
                    _STATE["pending"] = True
                _LOG.info("map serve: the library was encrypted during the build; not served, rebuilding without offload")
                return
            with _LOCK:
                if spill and rollup_serve._on_frozen_drive(spill):  # R813 / row 390: kept, never served
                    _STATE["pending"] = True
                    _LOG.info("map serve: the build's offload folder is on a data drive that is not the marked one; not served")
                    return
                if spill and rollup_serve._corpus_encrypted():
                    # Again under the lock the encryption's close takes (open-on-main row 50): encrypted just after the check above.
                    _STATE["pending"] = True
                    _LOG.info("map serve: the library was encrypted during the build; not served, rebuilding without offload")
                    return
                old = _STATE["con"]
                old_spill = _STATE.get("spill")
                _STATE["con"] = con
                _STATE["spill"] = spill or None
                _STATE["built_at"] = time.time()
                _STATE["rows"] = int(rows)
                _STATE["bind"] = built_bind
                settled = _STATE["places"] == places
                filled_in = settled and _STATE["old_places"]
                _STATE["token"] = token if settled else None
                _STATE["pending"] = _STATE["old_places"] = not settled
                served = True
                again = not settled
                if old is not None:
                    rollup_serve._close_con(old, old_spill)  # safe: serves hold _LOCK, so none is mid-query here
            if filled_in:
                from src.api import insights

                insights.forget_read_answers()  # the map's answer read from the build before
            rollup_serve._remove_spill(old_spill)  # the retired connection's folder, closed above; deleted outside the lock
        finally:
            if not served:  # a failed or empty build: this connection is never served, so neither it nor its folder may leak
                if con is not None:
                    rollup_serve._close_con(con, spill)
                rollup_serve._remove_spill(spill)  # after the close: DuckDB holds its files open until then
        _LOG.info("map serve: built in-memory source_coverage (%s rows)", rows)
    except Exception as exc:  # noqa: BLE001 - a background accelerator must never crash the app
        log_failure(_LOG, "map serve: background build failed", exc, level=logging.WARNING)
    finally:
        _BUILD_LOCK.release()
    if again:
        _trigger_build_async()


def _trigger_build_async() -> None:
    """Kick a background build if one is not already running (non-blocking)."""
    if not _BUILD_LOCK.acquire(blocking=False):
        return  # a build is already in flight
    thread = threading.Thread(target=_build_and_swap, name="map-rollup-build", daemon=True)
    try:
        thread.start()
    except Exception as exc:  # noqa: BLE001 - "can't start new thread" is what a memory-starved machine raises
        _BUILD_LOCK.release()  # the thread that would have released it never ran
        log_failure(_LOG, "map rollup: could not start the build thread", exc, level=logging.WARNING)


def _maybe_refresh(session: Session, *, force_check: bool = False) -> None:
    """The P1.10 CHANGE GATE (mirrors rollup_serve._maybe_refresh) — rebuild only when the
    corpus visibly changed (epoch bumped / mention-article-source id tails advanced) or the
    long backstop elapsed; never on a bare timer. Call only with a session on the SAME bind
    the rollup was built over (the caller checks ``_same_bind`` first). Never blocks."""
    now = time.time()
    with _LOCK:
        built_at = _STATE["built_at"]
        token = _STATE["token"]
        checked_at = _STATE["checked_at"]
    age = now - built_at
    if age > _BACKSTOP_S:
        with _LOCK:
            _STATE["pending"] = True
        _trigger_build_async()
        return
    if age < _MIN_REBUILD_S:
        return  # churn bound: never rebuild more often than this
    if not force_check and now - checked_at < _CHECK_EVERY_S:
        return
    from src.analytics import serve_gate

    cur = serve_gate.change_token(session, articles=True, sources=True)
    with _LOCK:
        _STATE["checked_at"] = now
    if cur is None:
        return  # can't tell -> stay on the backstop cadence (never churn on doubt)
    if token is None or cur != token:
        with _LOCK:
            _STATE["pending"] = True
        _trigger_build_async()


def refresh(session: Session | None = None) -> None:
    """(Re)build trigger — called from warm_cache after a scrape pass so the served rollup
    picks up new sources/articles. CHANGE-GATED since P1.10: a pass that changed nothing no
    longer forces a full rebuild. No-op unless enabled. Never blocks."""
    if not serve_enabled():
        return
    with _LOCK:
        have = _STATE["con"] is not None
        built_bind = _STATE["bind"]
    if not have:
        _trigger_build_async()
        return
    if session is None or not _same_bind(session, built_bind):
        # Can't run the cheap check against this rollup -> the old unconditional rebuild
        # (rebuild-on-doubt; _BUILD_LOCK bounds the cost).
        _trigger_build_async()
        return
    _maybe_refresh(session, force_check=True)


def places_changed() -> None:
    """The mentions' stored countries were filled in (``mention_places``), which the change token cannot see: build again now, and
    if that build is declined (an exclusive window) at the next check past the churn bound. A build under way that began before
    is served, then built again. Never blocks."""
    with _LOCK:
        _STATE["places"] += 1
        if _STATE["con"] is None:
            return  # nothing is served from the old values; a first build under way sees the number moved
        _STATE["token"] = None
        _STATE["pending"] = _STATE["old_places"] = True
    _trigger_build_async()


def _same_bind(session: Session | None, built_bind) -> bool:
    """True only when ``session`` queries the SAME database the current rollup was built over
    (#572: a process-lifetime singleton must never answer for a database it was not built
    from). Serving a session bound to a DIFFERENT engine would return another corpus's
    numbers, so those callers fall back to the live query."""
    if session is None or built_bind is None:
        return False
    try:
        return session.get_bind() is built_bind
    except Exception:  # noqa: BLE001 - any doubt -> live fallback
        return False


def map_coverage(session: Session) -> dict | None:
    """The full ``source_country_counts``-shaped dict served from the in-memory
    source_coverage rollup, or ``None`` to fall back to the live query.

    The rollup carries per-country sources / articles / keyword mentions / tone; the
    unlocated per-language donut is computed LIVE from the caller's session (a small
    ``sources -> articles.language`` scan) so the payload is byte-identical to the live
    query. Returns ``None`` (fallback) when: not enabled, the rollup is not built yet, a
    DIFFERENT database than the caller's, empty, or ANY error. Kicks a background
    (re)build when the rollup is missing or the change gate detects a newer corpus state
    (P1.10), serving the current one meanwhile."""
    if not serve_enabled():
        return None
    from src.analytics import columnar

    with _LOCK:
        have = _STATE["con"] is not None
        built_bind = _STATE["bind"]
    if not have:
        _trigger_build_async()  # background; returns immediately
        return None  # nothing built yet -> live fallback (a build is now underway)
    if not _same_bind(session, built_bind):
        return None  # rollup reflects a DIFFERENT database than this caller -> live fallback
    _maybe_refresh(session)  # change-gated background rebuild; serves the current build
    try:
        with _LOCK:
            con = _STATE["con"]
            if con is None:
                return None
            rows = columnar.source_coverage_rows(con)
    except Exception as exc:  # noqa: BLE001 - any serve failure -> live fallback
        log_failure(_LOG, "map serve: source_coverage serve failed; falling back to live", exc, level=logging.WARNING)
        return None
    if not rows:
        return None  # cold/empty rollup -> live fallback
    try:
        return _assemble(session, rows)
    except Exception as exc:  # noqa: BLE001 - reconstruction failure -> live fallback
        log_failure(_LOG, "map serve: reassembly failed; falling back to live", exc, level=logging.WARNING)
        return None


def _assemble(session: Session, rows: list[dict]) -> dict:
    """Reconstruct the exact ``source_country_counts`` shape from the rollup rows plus the
    LIVE unlocated per-language donut. Same by_country ordering as the live query."""
    from src.analytics.queries import unlocated_language_breakdown

    by_country: list[dict] = []
    unlocated: dict[str, object] = {"sources": 0, "articles": 0, "keywords": 0}
    total_sources = 0
    total_articles = 0
    for r in rows:
        total_sources += int(r["sources"])
        total_articles += int(r["articles"])
        if not r["country"]:  # the '' unlocated bucket -> never placed on the map
            unlocated["sources"] = int(r["sources"])
            unlocated["articles"] = int(r["articles"])
            unlocated["keywords"] = int(r["keywords"])
            continue
        by_country.append(
            {
                "country": r["country"],
                "sources": int(r["sources"]),
                "articles": int(r["articles"]),
                "keywords": int(r["keywords"]),
                "sentiment": r["sentiment"],
                "sentiment_n": int(r["sentiment_n"]),
            }
        )
    by_country.sort(key=lambda x: (-x["sources"], x["country"]))  # same order as live
    unlocated["by_language"] = unlocated_language_breakdown(session)  # live -> byte-identical
    return {
        "by_country": by_country,
        "unlocated": unlocated,
        "total_sources": total_sources,
        "total_articles": total_articles,
        "basis": basis(),
    }


def basis() -> dict:
    """The honesty disclosure attached when the response was served from the rollup: the
    source + as-of, plus (P1.10) whether a NEWER corpus state is known to exist than the
    one served (``stale``) and whether a rebuild is in flight (``rebuilding``) — the same
    stale-but-disclosed convention as rollup_serve. Not a score."""
    with _LOCK:
        built_at = _STATE["built_at"]
        pending = _STATE["pending"]
    age_s = (time.time() - built_at) if built_at else None
    stale = bool(built_at) and (pending or (age_s is not None and age_s > _BACKSTOP_S))
    rebuilding = _BUILD_LOCK.locked()
    note = (
        "Served from the in-memory per-country source-coverage rollup for speed. Article "
        "and keyword counts are exact as of the last rollup build; the source and "
        "candidate counts and the unlocated per-language donut are computed live. New "
        "articles appear after the next background rebuild."
    )
    if stale or rebuilding:
        note += (
            " A newer corpus state was detected — these are the PREVIOUS build's numbers, "
            "served stale-but-disclosed (see as_of) while the background rebuild runs."
        )
    return {
        "source": "columnar-rollup",
        "as_of": (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(built_at)) if built_at else None
        ),
        "age_seconds": int(age_s) if age_s is not None else None,
        "stale": stale,
        "rebuilding": rebuilding,
        "note": note,
    }
