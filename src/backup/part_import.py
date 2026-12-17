"""Row 1084 (R1040 design B, R1051, R1053): an opt-in import writes the articles it can into NEW library parts.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

An import with the option on still merges as before: every source, keyword and other shared row goes into the working
copy, which replaces the main file at the swap. What changes is WHERE an incoming article goes.

PHASE 1, in the merge (:func:`plan_library_part`, a step after the derived-row carry plan and before the article step).
Each incoming article is placed before any article row is written (R1051): it is bound for a part only when ALL of these
hold, and otherwise it is merged into the main file exactly as before, with every row it has:

* its analysis is carried (the keyword stamp verified, and the places-and-entities stamp too when this machine has an
  engine for them), so the part never needs the re-index, which reads the main file only;
* it is new: its hash is in neither the main file, nor any part, nor twice in the backup;
* the backup holds no row for it in a SHARED table keyed to articles (:func:`keyed_elsewhere`: a row there cannot name an
  article in another file), and none of its links names a shared row (``NULL_IN_SEGMENTS``: a part keeps those NULL, so
  copying would drop them).

The article step then leaves the part-bound articles out, so none of their rows reaches the main file.

PHASE 2, after the swap (:func:`load_library_parts`). The live main file now holds every shared row the part articles
name. Their rows are read from the staged backup and written through :mod:`src.database.segment_write`'s bulk load, at
most :data:`PART_CAP` articles per part (Plan, item 4), each part sealed once. Every article is judged by the junk
screening's one rule path (:func:`src.analytics.quarantine_job.judge_one`) before it is written, junk is stamped in the
part, and the part records the rule version it was screened with (R1053); a part whose articles were not all judged is
never sealed. The carry plan is computed again here, on the live file, because its keyword map names the keywords the
swap just brought in; an article it no longer carries is not imported and the report says so (run the import again:
the import is additive). A failure abandons the part being loaded, whose file is removed whole: never a partial article.

The keyword counters are NOT moved for part articles: the aggregates read the main file only, and say how many articles
of the other parts they leave out (row 1082)."""
from __future__ import annotations

import functools
import logging
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: Plan, row 1084 item 4: the most articles one part holds. A part's index sort runs in memory (R825) at the seal; 100,000
#: articles peaked at 954 MB on the bench, so 200,000 fits a 3-4 GB machine. A larger import writes several parts.
PART_CAP = 200_000

#: Articles written per transaction of a load.
_CHUNK = 2_000

#: The merge option that turns phase 1 on (``merge._set_merge_option``).
OPTION = "library_part"

#: The merge's results key under which the caller's dict receives phase 1's ids and source map (never in the report: a
#: list of every part-bound id does not belong in ``counts_json``).
SINK = "_library_part_sink"

#: The per-article tables phase 2 copies into a part (besides ``articles``).
_COPIED = (
    "keyword_mentions", "article_mentioned_places", "article_entities", "article_index_stamps", "article_www_stamps",
    "article_mentioned_dates", "article_links",
)


@functools.cache
def keyed_elsewhere() -> tuple[str, ...]:
    """Every table outside a part whose rows name an article (a foreign key to ``articles``), from the models."""
    from src.database.models import Base
    from src.database.segment_schema import SEGMENT_TABLES

    out = set()
    for table in Base.metadata.tables.values():
        if table.name in SEGMENT_TABLES:
            continue
        if any(fk.column.table.name == "articles" for fk in table.foreign_keys):
            out.add(table.name)
    return tuple(sorted(out))


def _now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


# --------------------------------------------------------------------------------------------------------------------
# Phase 1: which incoming articles go into a part (the merge's working copy, the backup attached as ``inc``)
# --------------------------------------------------------------------------------------------------------------------

def ensure_plan_table(con: Any) -> None:
    """``temp.part_bound``: the incoming ids bound for a part. Created empty when phase 1 did not run, so the article step
    leaves nothing out."""
    con.execute("CREATE TEMP TABLE IF NOT EXISTS part_bound (old INTEGER PRIMARY KEY)")


def plan_library_part(con: Any, batch_id: int, results: dict) -> None:
    """Phase 1 (a merge step): fill ``temp.part_bound`` and say how many incoming articles go where."""
    from src.backup import merge as m

    ensure_plan_table(con)
    con.execute("DELETE FROM temp.part_bound")
    plan: dict[str, Any] = {"on": False, "planned": 0, "to_main": {}}
    sink = results.get(SINK)
    if m._merge_option(con, OPTION, "0") != "1" or not isinstance(sink, dict):
        return
    results["_library_part"] = plan
    sink.update(ids=[], source_map={})
    plan["on"] = True
    carry = results.get("_derived_carry") or {}
    if not carry.get("engine"):
        plan["reason"] = "the backup's analysis cannot be carried here: every article goes into the main file"
        return
    if not m._inc_has_table(con, "articles"):
        return
    www = bool(carry.get("www_engine"))
    clauses = ["cp.kw = 1"] + (["cp.www = 1"] if www else [])
    clauses.append("NOT EXISTS (SELECT 1 FROM main.articles a WHERE a.hash = i.hash)")
    clauses.append("NOT EXISTS (SELECT 1 FROM inc.articles j WHERE j.hash = i.hash AND j.id <> i.id)")
    for table in keyed_elsewhere():
        if m._inc_has_table(con, table) and m._has_column(con, "inc", table, "article_id"):
            clauses.append(f"NOT EXISTS (SELECT 1 FROM inc.{m._ident(table)} x WHERE x.article_id = i.id)")
    if m._inc_has_table(con, "article_links"):
        named = [c for c in ("external_source_id", "source_article_id") if m._has_column(con, "inc", "article_links", c)]
        if named:
            clauses.append(
                "NOT EXISTS (SELECT 1 FROM inc.article_links l WHERE l.article_id = i.id AND ("
                + " OR ".join(f"l.{c} IS NOT NULL" for c in named) + "))"
            )
    con.execute(
        "INSERT INTO temp.part_bound (old) SELECT i.id FROM temp.carry_plan cp"  # noqa: S608  # nosec B608 # every clause is a literal of this module or a models table name quoted by _ident
        " JOIN inc.articles i ON i.id = cp.old JOIN temp.map_sources ms ON ms.old = i.source_id"
        " WHERE " + " AND ".join(clauses)
    )
    in_parts = _hashes_in_parts(con)
    if in_parts is None:
        con.execute("DELETE FROM temp.part_bound")
        plan["reason"] = "a library part could not be read, so a duplicate could not be ruled out: every article goes into the main file"
        return
    if in_parts:
        con.executemany("DELETE FROM temp.part_bound WHERE old = ?", [(i,) for i in in_parts])
        plan["to_main"]["already_in_a_part"] = len(in_parts)
    sink["ids"] = [int(r[0]) for r in con.execute("SELECT old FROM temp.part_bound ORDER BY old")]
    plan["planned"] = len(sink["ids"])
    sink["source_map"] = {
        int(o): int(n) for o, n in con.execute(
            "SELECT ms.old, ms.new FROM temp.map_sources ms WHERE ms.old IN"
            " (SELECT i.source_id FROM inc.articles i JOIN temp.part_bound pb ON pb.old = i.id)"
        )
    }
    total = int(con.execute("SELECT count(*) FROM inc.articles").fetchone()[0])
    plan["to_main"]["other"] = total - plan["planned"] - plan["to_main"].get("already_in_a_part", 0)


#: Hashes looked up per statement in one part.
_HASH_CHUNK = 500


def _hashes_in_parts(con: Any) -> list[int] | None:
    """The part-bound ids whose hash a library part already holds (each part's own UNIQUE index on ``hash``), or None
    when a part registered here could not be read."""
    from src.database import segment_open

    if not segment_open.wait_started(60):
        return None
    seg_set = segment_open.current_set()
    if seg_set is None:
        return None if segment_open.segments_closed() else []
    rows = con.execute(
        "SELECT pb.old, i.hash FROM temp.part_bound pb JOIN inc.articles i ON i.id = pb.old ORDER BY pb.old"
    ).fetchall()
    by_hash = {h: int(o) for o, h in rows}
    hashes = list(by_hash)
    found: set[int] = set()
    for seg in seg_set.segments:
        with seg_set.borrow(seg.seg_no) as part:
            if part is None:
                return None
            found.update(_found_in(part, hashes, by_hash))
    return sorted(found)


def _found_in(part: Any, hashes: list[str], by_hash: dict[str, int]) -> Iterator[int]:
    for i in range(0, len(hashes), _HASH_CHUNK):
        chunk = hashes[i : i + _HASH_CHUNK]
        q = f"SELECT hash FROM articles WHERE hash IN ({','.join('?' * len(chunk))})"  # noqa: S608  # nosec B608 # one "?" per value
        for (h,) in part.execute(q, chunk):
            yield by_hash[h]


# --------------------------------------------------------------------------------------------------------------------
# Phase 2: the part-bound articles written into new parts (after the swap)
# --------------------------------------------------------------------------------------------------------------------

class PartImportError(Exception):
    """The load into a part stopped; the part being loaded was abandoned whole."""


def load_library_parts(
    staged_corpus: Path,
    plan: dict,
    *,
    batch_id: int,
    key: str | None = None,
    shared_factory: Callable[[], Any] | None = None,
    progress: Callable[[int, int], None] | None = None,
    main_path: Path | None = None,
) -> dict[str, Any]:
    """Phase 2: write ``plan``'s articles (phase 1's ``results["_library_part"]``) into new parts. Returns the report:
    ``loaded`` (articles written), ``junk`` (of them, stamped by the screening), ``parts`` (one entry per sealed part),
    ``not_imported`` (articles phase 1 left out of the main file that no part took, with the reason)."""
    from src.analytics.criteria_calibration import CRITERIA_VERSION

    out: dict[str, Any] = {"loaded": 0, "junk": 0, "parts": [], "not_imported": 0, "screened_with": CRITERIA_VERSION}
    ids = list(plan.get("ids") or [])
    if not ids:
        return out
    from src.backup.sqlite_backup import live_db_path

    main = main_path if main_path is not None else live_db_path()
    shared = shared_factory() if shared_factory is not None else _live_shared(main, key)
    try:
        reader = _reader(main, staged_corpus, plan, batch_id, key)
    except BaseException:
        shared.close()
        raise
    try:
        carried = reader.carried(ids)
        out["not_imported"] = len(ids) - len(carried)
        if out["not_imported"]:
            out["not_imported_reason"] = "their analysis could no longer be carried; import the backup again to add them"
        done = 0
        for start in range(0, len(carried), PART_CAP):
            part_ids = carried[start : start + PART_CAP]
            sealed, junk = _load_one_part(shared, reader, part_ids, key, CRITERIA_VERSION, progress, done, len(carried))
            done += len(part_ids)
            out["loaded"] += len(part_ids)
            out["junk"] += junk
            out["parts"].append({"part": sealed.seg_no, "articles": len(part_ids), "junk": junk})
    except Exception as exc:
        out["not_imported"] += len(ids) - out["not_imported"] - out["loaded"]
        out["error"] = type(exc).__name__
        log_failure(_LOG, "an import into a new library part stopped; that part was abandoned whole", exc)
    finally:
        reader.close()
        shared.close()
    return out


def _live_shared(main: Path, key: str | None) -> Any:
    from src.database.connect import connect

    con = connect(main, key=key, check_same_thread=False)
    con.isolation_level = None
    return con


def _load_one_part(shared: Any, reader: _Reader, part_ids: Sequence[int], key: str | None, criteria: str,
                   progress: Callable[[int, int], None] | None, done: int, total: int) -> tuple[Any, int]:
    from src.database import segment_write

    load = segment_write.open_bulk_load(shared, key=key, size=len(part_ids))
    junk = judged = 0
    with load:
        for i in range(0, len(part_ids), _CHUNK):
            chunk = part_ids[i : i + _CHUNK]
            with load.transaction() as t:
                j, n = _write_chunk(t, reader, chunk, criteria)
            junk += j
            judged += n
            if progress is not None:
                try:
                    progress(done + i + len(chunk), total)
                except Exception as exc:  # noqa: BLE001 - reporting never stops a load
                    log_failure(_LOG, "part import progress report failed", exc, level=logging.DEBUG)
        if judged != len(part_ids):
            raise PartImportError("not every article of the part was screened; the part is not sealed")
        sealed = load.seal(screened_with=criteria)
    return sealed, junk


def _write_chunk(t: Any, reader: _Reader, chunk: Sequence[int], criteria: str) -> tuple[int, int]:
    """One transaction: the chunk's articles (judged first), then every per-article row, mapped to the new ids."""
    from src.analytics.quarantine_job import judge_one

    articles = reader.articles(chunk)
    now = _now()
    junk = 0
    for row in articles:
        signal = judge_one(row["url"], row["word_count"], row["content"], row["language"], row["detected_language"])
        if signal is not None and row.get("quarantined") is not True and row.get("quarantined") != 1:
            row.update(quarantined=True, quarantine_reason=signal, quarantine_criteria_version=criteria,
                       quarantined_at=now)
            junk += 1
    old_ids = [row.pop("_old") for row in articles]
    new_ids = t.add_articles(articles)
    new_of = dict(zip(old_ids, new_ids, strict=True))
    for table in _COPIED:
        rows = reader.rows(table, old_ids, new_of, now)
        if rows:
            t.add_rows(table, rows)
    return junk, len(articles)


class _Reader:
    """The staged backup read for phase 2, with the carry plan computed again on the live main file."""

    def __init__(self, con: Any, plan: dict, www: bool) -> None:
        self.con = con
        self.plan = plan
        self.www = www
        self._carry: dict[int, tuple] = {}

    def close(self) -> None:
        try:
            self.con.close()
        except Exception as exc:  # noqa: BLE001 - a read connection
            log_failure(_LOG, "the part import's reader did not close", exc, level=logging.DEBUG)

    def carried(self, ids: Sequence[int]) -> list[int]:
        """The ids the carry plan still carries in full, in id order; their plan rows kept for the writes."""
        clause = "kw = 1" + (" AND www = 1" if self.www else "")
        want = set(ids)
        for row in self.con.execute(
            "SELECT old, source_id, inputs, observed_on, country, language, top_keyword_id, top_keyword_count,"  # noqa: S608  # nosec B608 # literal clause
            f" top_keyword_tied_n, www_inputs, key_lang FROM temp.carry_plan WHERE {clause} ORDER BY old"
        ):
            if row[0] in want:
                self._carry[int(row[0])] = tuple(row)
        return sorted(self._carry)

    def _ids_table(self, ids: Sequence[int]) -> None:
        self.con.execute("DROP TABLE IF EXISTS temp.part_chunk")
        self.con.execute("CREATE TEMP TABLE part_chunk (old INTEGER PRIMARY KEY)")
        self.con.executemany("INSERT INTO temp.part_chunk (old) VALUES (?)", [(i,) for i in ids])

    def articles(self, ids: Sequence[int]) -> list[dict]:
        from src.backup import merge as m

        self._ids_table(ids)
        cols = [c for c in _ARTICLE_COLUMNS if m._has_column(self.con, "inc", "articles", c)]
        country = m._cc(self.con, "articles", "country") if "country" in cols else None
        select = ", ".join(country if (c == "country" and country) else f"i.{c}" for c in cols)
        cur = self.con.execute(
            f"SELECT i.id, i.source_id, {select} FROM temp.part_chunk pc JOIN inc.articles i ON i.id = pc.old"  # noqa: S608  # nosec B608 # columns from this module's list, checked against the backup
            " ORDER BY i.id"
        )
        out = []
        smap = self.plan["source_map"]
        for r in cur:
            row = dict(zip(cols, r[2:], strict=True))
            for c in ("url", "word_count", "content", "language", "detected_language"):
                row.setdefault(c, None)
            cp = self._carry[int(r[0])]
            row.update(_old=int(r[0]), source_id=smap[int(r[1])], top_keyword_id=cp[6], top_keyword_count=cp[7],
                       top_keyword_tied_n=cp[8])
            out.append(row)
        return out

    def rows(self, table: str, old_ids: Sequence[int], new_of: dict[int, int], now: str) -> list[dict]:
        from src.backup import merge as m

        if table == "keyword_mentions":
            return self._mentions(new_of, now)
        if table in ("article_index_stamps", "article_www_stamps"):
            return self._stamps(table, new_of, now)
        if not m._inc_has_table(self.con, table):
            return []
        cols = [c for c in _ROW_COLUMNS[table] if m._has_column(self.con, "inc", table, c)]
        if table == "article_mentioned_places" and "country" in cols:
            expr = {"country": m._cc(self.con, "article_mentioned_places", "country", "x")}
        else:
            expr = {}
        if table in ("article_mentioned_places", "article_entities") and not self.www:
            return []
        select = ", ".join(expr.get(c, f"x.{c}") for c in cols)
        group = _DEDUPE.get(table)
        where = f" AND x.id IN (SELECT MIN(y.id) FROM inc.{table} y JOIN temp.part_chunk q ON q.old = y.article_id GROUP BY {group})" if group else ""
        out = []
        for r in self.con.execute(
            f"SELECT x.article_id, {select} FROM temp.part_chunk pc JOIN inc.{table} x ON x.article_id = pc.old"  # noqa: S608  # nosec B608 # table from this module's list, columns checked against the backup
            + where + " ORDER BY x.article_id, x.id"
        ):
            row = dict(zip(cols, r[1:], strict=True))
            row["article_id"] = new_of[int(r[0])]
            if table in ("article_mentioned_places", "article_entities"):
                row["created_at"] = now
            out.append(row)
        return out

    def _mentions(self, new_of: dict[int, int], now: str) -> list[dict]:
        out = []
        for old, kid, count, offset in self.con.execute(
            "SELECT im.article_id, ck.new, im.count, im.first_offset FROM temp.part_chunk pc"
            " JOIN temp.carry_plan cp ON cp.old = pc.old"
            " CROSS JOIN inc.keyword_mentions im ON im.article_id = pc.old"
            " JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = cp.key_lang"
            " ORDER BY ck.new, im.article_id"
        ):
            cp = self._carry[int(old)]
            out.append({"keyword_id": kid, "article_id": new_of[int(old)], "count": count, "first_offset": offset,
                        "observed_on": cp[3], "country": cp[4], "city": None, "language": cp[5],
                        "source_id": cp[1], "extractor": "baseline",
                        "created_at": now})
        return out

    def _stamps(self, table: str, new_of: dict[int, int], now: str) -> list[dict]:
        from src.analytics.engine_identity import STAGE_VERSIONS

        carry = self.plan.get("_carry") or {}
        kw = table == "article_index_stamps"
        engine = carry.get("engine") if kw else carry.get("www_engine")
        if not engine:
            return []
        return [
            {"article_id": new_of[old], "engine": engine, "inputs": self._carry[old][2 if kw else 9], "stamped_at": now,
             "stage_version": STAGE_VERSIONS["kw" if kw else "www"], "carried_from_batch": self.plan.get("_batch_id")}
            for old in sorted(new_of)
        ]


#: The article columns a part copies from the backup (``source_id`` and the top keyword are mapped, ``id`` is the part's).
_ARTICLE_COLUMNS = (
    "url", "canonical_url", "title", "content", "compressed_content", "published_at", "language", "hash", "created_at",
    "updated_at", "region", "country", "author", "word_count", "reading_time", "sentiment_score", "sentiment_label",
    "detected_language", "server_ip", "ip_observed_at", "server_ip_reason", "content_multihash", "canon_version",
    "quarantined", "quarantine_reason", "quarantine_criteria_version", "quarantined_at", "source_revision",
    "newsletter_list_id", "newsletter_attached_via", "feed_entry_published_at", "fetched_host",
)

#: The columns copied for each other per-article table (``article_id`` mapped; the id is the part's).
_ROW_COLUMNS: dict[str, tuple[str, ...]] = {
    "article_mentioned_places": ("name", "country", "kind", "mentions", "snippet", "lat", "lon", "note", "extractor"),
    "article_entities": ("name", "entity_class", "mentions", "snippet", "note", "extractor"),
    "article_mentioned_dates": ("mentioned_on", "precision", "snippet", "confidence", "extractor", "status", "created_at"),
    "article_links": ("url", "normalized_url", "link_text", "position", "link_type", "classification", "is_followable",
                      "is_working", "last_checked_at", "redirect_url", "http_status", "created_at", "updated_at"),
}

#: The merge's own identity of a row within one article (a backup may hold the same row twice): the first is kept.
_DEDUPE: dict[str, str] = {
    "article_mentioned_dates": "y.article_id, y.mentioned_on, y.precision",
    "article_links": "y.article_id, y.url, y.position",
}


def _reader(main: Path, staged_corpus: Path, plan: dict, batch_id: int, key: str | None) -> _Reader:
    """A connection to the LIVE main file (read only by this module), memory temp, the backup attached as ``inc``, the
    source map loaded and the carry plan computed again."""
    from src.backup import merge as m
    from src.database.connect import attach, connect

    con = connect(main, key=key, read_only=True, check_same_thread=False)  # temp tables only, never the file
    try:
        con.isolation_level = None
        con.execute("PRAGMA temp_store = MEMORY")  # R825: never a plaintext temporary file
        attach(con, staged_corpus, "inc")
        con.execute("CREATE TEMP TABLE map_sources (old INTEGER PRIMARY KEY, new INTEGER NOT NULL)")
        con.executemany("INSERT INTO temp.map_sources (old, new) VALUES (?, ?)", sorted(plan["source_map"].items()))
        results: dict[str, Any] = {}
        m._plan_derived_carry(con, batch_id, results)
        carry = results.get("_derived_carry") or {}
        plan = {**plan, "_carry": carry, "_batch_id": int(batch_id)}
        return _Reader(con, plan, bool(carry.get("www_engine")))
    except BaseException:
        con.close()
        raise


__all__ = ["OPTION", "PART_CAP", "SINK", "PartImportError", "ensure_plan_table", "keyed_elsewhere", "load_library_parts",
           "plan_library_part"]
