"""WHEN THE TEXT-ANALYSIS LIBRARIES ON THIS COMPUTER CHANGED (row 553, R880 point 4 as ruled 2026-11-29).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FAULT. On the live store a change to one of :data:`~src.analytics.engine_identity.ENGINE_DISTRIBUTIONS` re-extracts nothing:
the auto-index drains only articles with no mentions (``store._unindexed_query``), new articles are stamped with the new engine,
and the only whole-corpus pass is the user's own click. So the corpus mixed two analyses and nothing said so. This module reads
that mix and says it; it STARTS NOTHING (ruling point 1: the app never re-analyses the corpus because libraries changed, only the
user's click does), and ``tests/test_library_change_row553.py`` holds that by source.

WHAT IS COUNTED. An article whose keyword stamp names an engine this machine does not accept as current, AND whose engine record
(``index_engines``, believed only when it recomputes to its own id) differs from the current one in a library that FEEDS something
for that engine's extractor (:data:`LIBRARY_FEEDS`). Every value is read, never estimated: when some old engine with articles has no
readable record while a change is known, the count is ``None`` ("could not be read", R775), never a partial sum passed off as whole.

WHAT A LIBRARY FEEDS, from the code that imports it (checked 2026-11-29, so a reader can re-check it):

* ``simplemma`` -- the lemma forms of keywords (``src/analytics/lemma.py``);
* ``jieba``, ``janome``, ``pythainlp`` -- the word splitting of Chinese, Japanese and Thai keywords (``segmentation.py``);
* ``vaderSentiment`` -- sentiment (``sentiment.py``, ``vader_linear.py``);
* ``py3langid`` -- the deduced article language (``langdetect.py``). It runs only for an article with no language yet
  (``store._resolve_known_language``), so a re-index KEEPS each article's earlier deduction: the notice says so;
* ``spacy`` -- read only by the ``spacy`` extractor (``extract.SpacyExtractor``); under ``baseline`` it feeds nothing, although its
  version is in the engine id. Counting it there would claim a mix that does not exist.

Dates feed on none of them (``timemap.datestore`` reads ``article.language``, never the deduced one), and the places-and-entities
stage records no library at all (``engine_identity.www_engine_components``), so neither is ever named here.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

_LOG = logging.getLogger(__name__)

#: Which counts each library feeds, per the module docstring. ``"keywords"``, ``"sentiment"``, ``"languages"``.
LIBRARY_FEEDS: dict[str, tuple[str, ...]] = {
    "simplemma": ("keywords",),
    "jieba": ("keywords",),
    "janome": ("keywords",),
    "pythainlp": ("keywords",),
    "vaderSentiment": ("sentiment",),
    "py3langid": ("languages",),
    "spacy": ("keywords",),
}
#: Libraries an extractor never reads, by the extractor name an engine record holds.
_UNREAD_BY: dict[str, frozenset[str]] = {"baseline": frozenset({"spacy"})}
#: The order counts are named in, whatever order the libraries came in.
_FEED_ORDER = ("keywords", "sentiment", "languages")

#: The most distinct old engines looked up; the articles of the rest count as could not be read.
_ENGINES_MAX = 1_000
#: A real record is under 1 KB; a longer one is not parsed (could not be read).
_RECORD_MAX_BYTES = 16_384


def feeds_for(lib: str, extractor: object) -> tuple[str, ...]:
    if lib in _UNREAD_BY.get(str(extractor), frozenset()):
        return ()
    return LIBRARY_FEEDS.get(lib, ())


#: A version as this machine's metadata writes it. A record restored from a backup is text someone else wrote, so anything else is
#: shown as ``?`` rather than copied into a screen or a log.
_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+!_-]{0,39}")


def _version_text(v: object) -> str | None:
    """None for "not installed" (the screen words it, x12); ``?`` for a value that is not a plain version."""
    if v is None:
        return None
    return v if isinstance(v, str) and _VERSION_RE.fullmatch(v) else "?"


def classify(engine_counts: list[tuple[str | None, int]], records: dict[str, str], current: dict, accepted: tuple[str, ...]) -> dict:
    """The library change in ``engine_counts`` (``[(stamp engine, articles)]``) against the ``current`` components.

    ``records`` maps an engine id to its ``index_engines.components`` text. Returns ``{"changed": bool, "articles": int | None,
    "libraries": [{"name", "before", "after"}], "feeds": [...]}``: ``changed`` is True only when a readable record shows a feeding
    library that differs; ``articles`` is None when an old engine with articles could not be read while a change is known."""
    from src.analytics.engine_identity import recorded_components

    mine = set(accepted)
    raw = current.get("distributions")
    now_dists: dict = raw if isinstance(raw, dict) else {}
    libs: dict[tuple[str, str | None, str | None], None] = {}
    feeds: set[str] = set()
    counted = 0
    unread = 0
    others = [(e, int(n)) for e, n in engine_counts if e not in mine and int(n) > 0]
    for i, (engine, n) in enumerate(others):
        theirs = recorded_components(engine, records.get(engine or "")) if i < _ENGINES_MAX else None
        if theirs is None:
            unread += n
            continue
        old_dists = theirs.get("distributions")
        if not isinstance(old_dists, dict):
            unread += n
            continue
        extractor = theirs.get("extractor")
        differs = False
        for lib in sorted(now_dists):  # names from THIS machine's record, never from a stored one (component_differences' rule)
            before, after = old_dists.get(lib), now_dists.get(lib)
            if before == after:
                continue
            f = feeds_for(lib, extractor)
            if not f:
                continue
            differs = True
            feeds.update(f)
            libs[(lib, _version_text(before), _version_text(after))] = None
        if differs:
            counted += n
    changed = bool(libs)
    return {
        "changed": changed,
        "articles": (counted if not unread else None) if changed else 0,
        "libraries": [{"name": a, "before": b, "after": c} for a, b, c in libs],
        "feeds": [f for f in _FEED_ORDER if f in feeds],
    }


def _read_records(conn, engines: list[str]) -> dict[str, str]:
    from sqlalchemy import bindparam, text

    out: dict[str, str] = {}
    for i in range(0, len(engines), 200):
        part = engines[i:i + 200]
        rows = conn.execute(
            text(
                "SELECT engine, components FROM index_engines WHERE stage = 'kw' AND engine IN :ids"
                " AND typeof(components) = 'text' AND length(CAST(components AS BLOB)) <= :cap"
            ).bindparams(bindparam("ids", expanding=True)),
            {"ids": part, "cap": _RECORD_MAX_BYTES},
        ).fetchall()
        for e, blob in rows:
            if isinstance(e, str) and isinstance(blob, str):
                out[e] = blob
    return out


def _current() -> tuple[dict, tuple[str, ...]]:
    from src.analytics.engine_identity import baseline_engine_ids, engine_record

    _id, blob = engine_record(extractor_name="baseline")
    return json.loads(blob), baseline_engine_ids()


def library_change_for(conn, engine_counts: list[tuple[str | None, int]]) -> dict:
    """:func:`classify` for ``engine_counts`` read on ``conn``, with the records it needs looked up there."""
    current, accepted = _current()
    wanted = [e for e, _n in engine_counts if isinstance(e, str) and e not in accepted][:_ENGINES_MAX]
    return classify(engine_counts, _read_records(conn, wanted), current, accepted)


def _has_other_kw_record(conn, accepted: tuple[str, ...]) -> bool:
    from sqlalchemy import bindparam, text

    row = conn.execute(
        text("SELECT 1 FROM index_engines WHERE stage = 'kw' AND engine NOT IN :ids LIMIT 1").bindparams(
            bindparam("ids", expanding=True)
        ),
        {"ids": list(accepted)},
    ).fetchone()
    return row is not None


def _has_pending_import(conn) -> bool:
    from sqlalchemy import text

    try:
        return conn.execute(text("SELECT 1 FROM merge_batches WHERE status = 'merged' LIMIT 1")).fetchone() is not None
    except Exception:  # noqa: BLE001 - a store without the merge tables has no pending import
        return False


_EARLIER_SQL = (
    "SELECT COALESCE(SUM(CASE WHEN st.engine IN :ids THEN 1 ELSE 0 END), 0),"
    " COALESCE(SUM(CASE WHEN st.engine NOT IN :ids"
    " AND st.engine NOT IN (SELECT engine FROM index_engines WHERE stage = 'kw') THEN 1 ELSE 0 END), 0)"
    " FROM article_index_stamps st"
)
#: The same, leaving out the articles a pending import carried (the drain extracts them again by itself).
_EARLIER_SQL_PENDING = (
    "SELECT COALESCE(SUM(CASE WHEN st.engine IN :ids THEN 1 ELSE 0 END), 0),"
    " COALESCE(SUM(CASE WHEN st.engine NOT IN :ids"
    " AND st.engine NOT IN (SELECT engine FROM index_engines WHERE stage = 'kw') THEN 1 ELSE 0 END), 0)"
    " FROM article_index_stamps st WHERE NOT EXISTS (SELECT 1 FROM merged_rows m JOIN merge_batches b ON b.id = m.batch_id"
    " WHERE m.table_name = 'articles' AND m.row_id = st.article_id AND b.status = 'merged')"
)


def _earlier_analysis(conn, accepted: tuple[str, ...]) -> dict:
    """Row 1003 (R1006): ``{"earlier_articles", "current_articles"}``. ``earlier_articles`` counts the articles whose keyword stamp names
    an engine that is not current AND has no ``index_engines`` record: a build that kept no record of how it analysed. An install updated
    from 0.5.0 is that case (0.5.0 stamped every article it analysed but wrote no record), so :func:`classify` can name no library while
    those articles keep 0.5.0's analysis; nothing re-analyses them by itself (``store._unindexed_query`` drains only articles with NO
    mentions). An engine WITH a record is :func:`classify`'s question and is left to it, so a difference that feeds nothing (spacy under
    baseline, an interpreter change) is never called a mix here. Articles of a pending import are left out: the drain extracts them again
    by itself. ``current_articles`` counts the current engine's stamps, so the mix is stated only when both exist. Exact: one pass over the
    stamps table, inside the read's ten-minute cache."""
    from sqlalchemy import bindparam, text

    sql = _EARLIER_SQL_PENDING if _has_pending_import(conn) else _EARLIER_SQL
    row = conn.execute(text(sql).bindparams(bindparam("ids", expanding=True)), {"ids": list(accepted)}).fetchone()
    current, earlier = (int(row[0]), int(row[1])) if row is not None else (0, 0)
    # ``current_engine`` (a hash, no path or text) lets the page remember a dismissal for THIS engine only: the next one shows again.
    return {"earlier_articles": earlier, "current_articles": current, "current_engine": accepted[0] if accepted else None}


def read_live_library_change(conn) -> dict:
    """The live store's mix (ruling point 2), and (row 1003) the articles whose analysis came from a build that kept no record of it
    (:func:`_earlier_analysis`). The library question stays cheap: no recorded keyword engine other than the current one means no
    library change can be shown, and the stamps are not read per engine."""
    from sqlalchemy import text

    _current_components, accepted = _current()
    earlier = _earlier_analysis(conn, accepted)
    if not _has_other_kw_record(conn, accepted):
        return {"available": True, "changed": False, "articles": 0, "libraries": [], "feeds": [], **earlier}
    rows = conn.execute(text("SELECT engine, COUNT(*) FROM article_index_stamps GROUP BY engine")).fetchall()
    out = library_change_for(conn, [(r[0] if isinstance(r[0], str) else None, int(r[1])) for r in rows])
    return {"available": True, **out, **earlier}


#: One read per this many seconds at most: the stamps table is read whole (narrow rows, no article page), and the figure only moves
#: when the user's own re-analysis runs. Concurrent callers share one read.
_TTL_S = 600.0
_cache: dict[str, Any] = {}
_cache_lock = threading.Lock()


def live_library_change(*, fresh: bool = False) -> dict:
    """:func:`read_live_library_change` on the live store, cached for :data:`_TTL_S`. A read that fails is ``{"available": False}``
    and is not cached, so the next call asks again. READ ONLY: no job, no write (row 553 point 1)."""
    with _cache_lock:
        hit = _cache.get("v")
        if hit is not None and not fresh and time.monotonic() - hit[0] < _TTL_S:
            return dict(hit[1])
        try:
            from src.database.session import session_scope

            with session_scope() as session:
                value = read_live_library_change(session)
        except Exception as exc:  # noqa: BLE001 - a notice must degrade, never 500
            from src.monitoring.secret_scrub import log_failure

            log_failure(_LOG, "could not read whether the text-analysis libraries changed", exc, level=logging.WARNING)
            return {"available": False}
        _cache["v"] = (time.monotonic(), value)
        return dict(value)


def invalidate() -> None:
    """Forget the cached read: called when a re-index job completes, so the notice never outlives the mix it reported."""
    with _cache_lock:
        _cache.clear()


#: The boot case (ruling point 3): what boot found BEFORE it asked for the drain of pending imports, kept for this process so the
#: drain's first statement can say it however late the screen is opened. None when boot found nothing pending.
_boot_statement: dict | None = None


def record_boot_library_change(value: dict | None) -> None:
    global _boot_statement
    _boot_statement = dict(value) if isinstance(value, dict) else None


def boot_library_change() -> dict | None:
    return dict(_boot_statement) if _boot_statement is not None else None


def libraries_text(libs: list[dict]) -> str:
    """``simplemma 1.1.2 → 1.2.0, py3langid …`` for a log line. Names and versions are this machine's metadata, never article text."""
    def v(x: object) -> str:
        return "not installed" if x is None else str(x)

    return ", ".join(f"{d.get('name')} {v(d.get('before'))} → {v(d.get('after'))}" for d in libs)
