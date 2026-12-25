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
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: Plan, row 1084 item 4: the most articles one part holds. A part's index sort runs in memory (R825) at the seal; 200,000
#: articles with 16 million keyword rows peaked at 1.48 GB under a 3 GB limit on the bench (4 CPU, encrypted, synthetic).
#: A larger import writes several parts.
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
def _required_columns() -> dict[str, tuple[str, ...]]:
    """Each copied table's NOT NULL columns in a part (its own schema, read from an in-memory copy), less the ids the
    load maps itself."""
    import sqlite3

    from src.database.segment_schema import segment_table_ddl

    mem = sqlite3.connect(":memory:")
    try:
        for sql in segment_table_ddl():
            mem.execute(sql)
        return {table: _not_null(mem, table) for table in _COPIED}
    finally:
        mem.close()


def _not_null(mem: Any, table: str) -> tuple[str, ...]:
    info = mem.execute(f"PRAGMA table_info({table})").fetchall()  # noqa: S608  # nosec B608 # a module literal
    return tuple(str(r[1]) for r in info if r[3] and not r[5] and r[1] not in ("article_id", "keyword_id"))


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

#: Row 1109 (R1070): why no library part is written, said in the plan (phase 1) or the load's report (phase 2). Translated x12.
NOT_ENCRYPTED = "the library is not encrypted, and library parts need an encrypted library: every article goes into the main file"
ENCRYPTING = "the library is being encrypted right now: every article goes into the main file"
ENCRYPTION_UNFINISHED = "the library's encryption is not finished: every article goes into the main file"
#: The same three, said by phase 2: its articles were already left out of the main file, so they were not imported at all.
LOAD_REFUSED = {
    NOT_ENCRYPTED: "the library is not encrypted, and library parts need an encrypted library: these articles were not "
                   "imported; import the backup again to add them",
    ENCRYPTING: "the library is being encrypted right now: these articles were not imported; import the backup again to add them",
    ENCRYPTION_UNFINISHED: "the library's encryption is not finished: these articles were not imported; import the backup again "
                           "to add them",
}


def parts_refusal(main: Path) -> str | None:
    """Row 1109 (R1070): the ONE guard every builder of a library part asks first, before it opens or writes anything.
    A sentence saying why no part is written, or None when parts may be written.

    Why: a part load reads the live main file through the encrypting driver (sqlcipher3), which an ATTACH of the
    import's keyed staged copy needs. On an unencrypted library the app's own connections hold that same file through
    the standard library's SQLite, and two SQLite libraries in one process do not see each other's locks (row 1020: a
    sqlcipher3 open beside them can truncate the ``-shm`` under them, SIGBUS). On an encrypted library every connection
    to the main file is sqlcipher3's, so the two never meet. Decided from the file itself at the moment of asking, never
    from a setting: a main file whose header is not encrypted (or cannot be read), an encryption running in this
    process, or a part still unencrypted beside an encrypted main file (an encryption not finished) all refuse."""
    from src.database.connect import is_encrypted_file

    try:
        encrypted = is_encrypted_file(Path(main)) is True
    except Exception:  # noqa: BLE001 - a header that cannot be read is not shown encrypted
        encrypted = False
    if not encrypted:
        # Refused either way; the words say whether an encryption is running in this process (the library's own export
        # leaves its header plaintext until the swap; another store's export may be the one counted, so the words can say
        # "being encrypted" for a plaintext library that is not: the refusal is the same). Asked only here: on an encrypted
        # main file a running export is another store's, or the library's own in the instant after its swap, when every
        # connection made before it is refused by ``library_generation``'s window; neither changes how the load opens it.
        try:
            from src.database import encrypt_tool

            return ENCRYPTING if encrypt_tool.export_running() else NOT_ENCRYPTED
        except Exception:  # noqa: BLE001 - whether one runs cannot be told: refused all the same
            return NOT_ENCRYPTED
    try:
        from src.database.encrypt_segments import parts_may_hold_plaintext

        # A parts folder that cannot be listed, or any part that may still be plaintext, is refused.
        if parts_may_hold_plaintext(Path(main)):
            return ENCRYPTION_UNFINISHED
    except Exception:  # noqa: BLE001 - cannot tell: refused
        return ENCRYPTION_UNFINISHED
    return None


def ensure_plan_table(con: Any) -> None:
    """``temp.part_bound``: the incoming ids bound for a part. Created empty when phase 1 did not run, so the article step
    leaves nothing out."""
    con.execute("CREATE TEMP TABLE IF NOT EXISTS part_bound (old INTEGER PRIMARY KEY)")
    # The incoming articles a library part already holds: duplicates, written nowhere (the main file's own check sees
    # only the main file, so without this a re-import would put a second copy there).
    con.execute("CREATE TEMP TABLE IF NOT EXISTS part_skip (old INTEGER PRIMARY KEY)")


def plan_library_part(con: Any, batch_id: int, results: dict) -> None:
    """Phase 1 (a merge step): fill ``temp.part_bound`` and say how many incoming articles go where."""
    from src.backup import merge as m

    ensure_plan_table(con)
    con.execute("DELETE FROM temp.part_bound")
    con.execute("DELETE FROM temp.part_skip")
    plan: dict[str, Any] = {"on": False, "planned": 0, "to_main": {}}
    sink = results.get(SINK)
    if m._merge_option(con, OPTION, "0") != "1" or not isinstance(sink, dict):
        return
    results["_library_part"] = plan
    sink.update(ids=[], source_map={})
    plan["on"] = True
    from src.database import segment_open

    if not segment_open.writes_enabled():
        plan["reason"] = "this build writes no library part: every article goes into the main file"
        return
    from src.backup.sqlite_backup import live_db_path

    try:
        main = live_db_path()
    except Exception:  # noqa: BLE001 - no main file to read: refused, and the merge goes on the normal way
        main = None
    m._ensure_identity_tables(con)
    # Row 1109 (R1070): asked before any article is bound for a part.
    refused = parts_refusal(main) if main is not None else NOT_ENCRYPTED
    if refused is not None:
        plan["reason"] = refused
        return
    carry = results.get("_derived_carry") or {}
    # Both halves of the analysis carried, or none goes to a part: the re-index that would make a missing half reads the
    # main file only, so a part article must arrive complete (places and entities included).
    if not carry.get("engine") or not carry.get("www_engine"):
        plan["reason"] = "the backup's analysis cannot be carried here in full: every article goes into the main file"
        return
    if not m._inc_has_table(con, "articles"):
        return
    clauses = ["cp.kw = 1", "cp.www = 1"]
    # Row 1085: an article carried by a SAMPLE goes to the main file, where its mark and its marked stamp are written with its rows.
    clauses += ["cp.kw_seen IS NULL", "cp.www_seen IS NULL"]
    # A row the part's NOT NULL or UNIQUE constraints would refuse sends its article to the main file, where the merge
    # refuses it before the swap exactly as before; the part path never meets it after the commit.
    clauses += ["i.hash IS NOT NULL", "i.url IS NOT NULL", "i.content IS NOT NULL", "i.canonical_url IS NOT NULL"]
    # Row 1313: neither an article held here (its checked pair) nor one stored under a neutral key goes to a part.
    clauses.append("i.id NOT IN (SELECT old FROM temp.article_twin)")
    clauses.append("i.id NOT IN (SELECT old FROM temp.article_key)")
    clauses.append("i.id NOT IN (SELECT old FROM temp.article_left)")
    # Every exclusion below is UNCORRELATED (``i.id NOT IN (SELECT ...)``): SQLite builds each list once, so a backup that
    # ships a table without its article_id index costs one scan, never one scan per article.
    clauses.append("i.hash NOT IN (SELECT hash FROM inc.articles WHERE hash IS NOT NULL GROUP BY hash HAVING count(*) > 1)")
    for table in keyed_elsewhere():
        if m._inc_has_table(con, table) and m._has_column(con, "inc", table, "article_id"):
            clauses.append(
                f"i.id NOT IN (SELECT article_id FROM inc.{m._ident(table)} WHERE article_id IS NOT NULL)"  # nosec B608 # a fixed table name, quoted
            )
    if m._inc_has_table(con, "article_links"):
        named = [c for c in ("external_source_id", "source_article_id") if m._has_column(con, "inc", "article_links", c)]
        if named:
            clauses.append(
                "i.id NOT IN (SELECT article_id FROM inc.article_links WHERE article_id IS NOT NULL AND ("  # nosec B608 # fixed column names
                + " OR ".join(f"{c} IS NOT NULL" for c in named) + "))"
            )
    # The copied rows' own NOT NULL columns (Opus read on #2700): a NULL there would refuse the whole part after the commit.
    for table, cols in _required_columns().items():
        held = [c for c in cols if m._inc_has_table(con, table) and m._has_column(con, "inc", table, c)]
        if held:
            clauses.append(
                f"i.id NOT IN (SELECT article_id FROM inc.{m._ident(table)} WHERE article_id IS NOT NULL AND ("  # noqa: S608  # nosec B608 # column names from the part's own schema
                + " OR ".join(f"{m._ident(c)} IS NULL" for c in held) + "))"
            )
    for table, key in _UNIQUE_IN_PART.items():
        if m._inc_has_table(con, table):
            clauses.append(
                f"i.id NOT IN (SELECT article_id FROM inc.{m._ident(table)} WHERE article_id IS NOT NULL"  # noqa: S608  # nosec B608 # module literals
                f" GROUP BY {key} HAVING count(*) > 1)"
            )
    con.execute(
        "INSERT INTO temp.part_bound (old) SELECT i.id FROM temp.carry_plan cp"  # noqa: S608  # nosec B608 # every clause is a literal of this module or a models table name quoted by _ident
        " JOIN inc.articles i ON i.id = cp.old JOIN temp.map_sources ms ON ms.old = i.source_id"
        " WHERE " + " AND ".join(clauses)
    )
    in_parts = _hashes_in_parts(con)
    if in_parts is None:
        con.execute("DELETE FROM temp.part_bound")
        plan["reason"] = ("a library part is still opening or could not be read, so a duplicate could not be ruled out: "
                          "every article goes into the main file")
        return
    if in_parts:
        con.executemany("DELETE FROM temp.part_bound WHERE old = ?", [(i,) for i in in_parts])
        con.executemany("INSERT OR IGNORE INTO temp.part_skip (old) VALUES (?)", [(i,) for i in in_parts])
        plan["already_in_a_part"] = len(in_parts)
        # Such a duplicate cannot take rows a shared table keys to an article (they cannot name an article in a part):
        # how many there were is stated, never dropped silently.
        dropped = 0
        for table in keyed_elsewhere():
            if m._inc_has_table(con, table) and m._has_column(con, "inc", table, "article_id"):
                dropped += int(con.execute(
                    f"SELECT count(*) FROM inc.{m._ident(table)} WHERE article_id IN (SELECT old FROM temp.part_skip)"  # noqa: S608  # nosec B608 # models table name, quoted
                ).fetchone()[0])
        if dropped:
            plan["rows_of_duplicates_in_parts_not_kept"] = dropped
    sink["ids"] = [int(r[0]) for r in con.execute("SELECT old FROM temp.part_bound ORDER BY old")]
    plan["planned"] = len(sink["ids"])
    if sink["ids"]:
        _note_owed(con, batch_id, plan["planned"])
    sink["source_map"] = {
        int(o): int(n) for o, n in con.execute(
            "SELECT ms.old, ms.new FROM temp.map_sources ms WHERE ms.old IN"
            " (SELECT i.source_id FROM inc.articles i JOIN temp.part_bound pb ON pb.old = i.id)"
        )
    }
    total = int(con.execute("SELECT count(*) FROM inc.articles").fetchone()[0])
    plan["to_main"]["other"] = total - plan["planned"] - plan.get("already_in_a_part", 0)


#: Hashes looked up per statement in one part.
_HASH_CHUNK = 500

#: How long phase 1 waits for the parts' start and open before it sends every article to the main file.
START_WAIT_S = 120.0

#: The UNIQUE keys of a part's per-article tables that the backup's own file may not enforce: an article with two rows
#: under one key goes to the main file (whose merge refuses or dedupes them as before).
_UNIQUE_IN_PART: dict[str, str] = {
    "article_mentioned_places": "article_id, name",
    "article_entities": "article_id, name, entity_class",
}

#: Row 1084: the durable record, in the main file, that a batch's part-bound articles are owed to a part. Written in the
#: working copy before the swap (so it goes live with it), cleared when phase 2 ends; one left behind means a crash between
#: the swap and the last seal, a load that stopped, or (row 1109) a load the guard refused because the library changed
#: between the merge and the load (that record keeps its planned count and no reason: the reason is in the run's report),
#: and :func:`owed_part_imports` says which batch to import again.
OWED_PREFIX = "library_part_owed:"


def _note_owed(con: Any, batch_id: int, n: int, reason: str | None = None) -> None:
    """The batch's record of articles in neither file yet: written with the planned count before the main file's swap,
    rewritten after the load with the count that no part took and why."""
    import json

    doc: dict[str, Any] = {"articles": int(n), "at": _now()}
    if reason:
        doc["reason"] = reason
    con.execute(
        "INSERT OR REPLACE INTO main.derived_meta (key, value) VALUES (?, ?)",
        (f"{OWED_PREFIX}{int(batch_id)}", json.dumps(doc)),
    )


def owed_part_imports(con: Any) -> list[dict]:
    """The batches whose part-bound articles never reached a part (a crash after the swap, a stopped or refused load):
    import them again."""
    import json

    out = []
    for k, v in con.execute("SELECT key, value FROM derived_meta WHERE key LIKE ?", (OWED_PREFIX + "%",)):
        try:
            out.append({"batch": int(k[len(OWED_PREFIX):]), **json.loads(v)})
        except (ValueError, TypeError):
            out.append({"batch": None})
    return out


def _clear_owed(shared: Any, batch_id: int) -> None:
    shared.execute("DELETE FROM derived_meta WHERE key = ?", (f"{OWED_PREFIX}{int(batch_id)}",))


def _hashes_in_parts(con: Any) -> list[int] | None:
    """The incoming ids whose hash a library part already holds (each part's own UNIQUE index on ``hash``), or None
    when a part registered here could not be read."""
    from src.database import segment_open
    from src.database.segments import registry

    if not segment_open.wait_started(START_WAIT_S):
        return None
    seg_set = segment_open.current_set()
    if seg_set is None and segment_open.segments_closed():
        return None
    # Every part the registry names must be in the open set: a part sealed since the set was read (an earlier import of
    # this process) would otherwise never be checked.
    named = {s.seg_no for s in registry(con) if s.file_name and s.state in ("open", "closed")}
    in_set = {s.seg_no for s in seg_set.segments} if seg_set is not None else set()
    if named - in_set:
        return None
    if seg_set is None:
        return []
    if not seg_set._done.wait(START_WAIT_S):  # the parts open after the registry read, in their own thread
        return None
    # EVERY incoming article the main file does not hold, part-bound or not: one a part holds is a duplicate either way.
    rows = con.execute(
        "SELECT i.id, i.hash FROM inc.articles i WHERE i.hash IS NOT NULL"
        # Row 1313: only a hash that is its own text's may say a part holds the article already.
        " AND i.id NOT IN (SELECT old FROM temp.article_twin) AND i.id NOT IN (SELECT old FROM temp.article_key) ORDER BY i.id"
    ).fetchall()
    by_hash = _ids_by_hash(rows)
    hashes = list(by_hash)
    found: set[int] = set()
    for seg in seg_set.segments:
        with seg_set.borrow(seg.seg_no) as part:
            if part is None:
                return None
            found.update(_found_in(part, hashes, by_hash))
    return sorted(found)


def _ids_by_hash(rows: Iterable[tuple[Any, Any]]) -> dict[str, list[int]]:
    """Every incoming id per hash: an older or foreign backup can hold one hash twice, and each copy is a duplicate."""
    out: dict[str, list[int]] = {}
    for o, h in rows:
        out.setdefault(h, []).append(int(o))
    return out


# A part's own rows are not judged again here: a part is written only by the phase below, from articles the identity step found to
# hold a hash of their own text (row 1313), and no released version ever wrote one (the segment write switch of segment_open.py is off).
def _found_in(part: Any, hashes: list[str], by_hash: dict[str, list[int]]) -> Iterator[int]:
    for i in range(0, len(hashes), _HASH_CHUNK):
        chunk = hashes[i : i + _HASH_CHUNK]
        q = f"SELECT hash FROM articles WHERE hash IN ({','.join('?' * len(chunk))})"  # noqa: S608  # nosec B608 # one "?" per value
        for (h,) in part.execute(q, chunk):
            yield from by_hash[h]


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
    ``not_imported`` (articles phase 1 left out of the main file that no part took, with the reason); ``refused`` True when
    :func:`parts_refusal` refused the load before anything was opened (row 1109)."""
    from src.analytics.criteria_calibration import CRITERIA_VERSION

    out: dict[str, Any] = {"loaded": 0, "junk": 0, "parts": [], "not_imported": 0, "screened_with": CRITERIA_VERSION}
    ids = list(plan.get("ids") or [])
    if not ids:
        return out
    from src.backup.sqlite_backup import live_db_path

    shared: Any = None
    reader: _Reader | None = None
    try:
        main = main_path if main_path is not None else live_db_path()
        why_not = parts_refusal(main)  # row 1109 (R1070): asked again here, before any connection to the main file opens
    except Exception:  # noqa: BLE001 - no main file to read: refused, nothing opened
        why_not = NOT_ENCRYPTED
    if why_not is not None:
        # Nothing is opened or written: the owed record phase 1 wrote keeps its planned count (the safe side; writing the reason
        # into it would need the connection just refused, so the reason is in this run's report only), and these articles are
        # in neither file until the backup is imported again, which the report says.
        out["not_imported"] = len(ids)
        out["not_imported_reason"] = LOAD_REFUSED[why_not]
        out["refused"] = True
        return out
    try:
        shared = shared_factory() if shared_factory is not None else _live_shared(main, key)
        reader = _reader(main, staged_corpus, plan, batch_id, key)
        carried = reader.carried(ids)
        refused = len(ids) - len(carried)
        if refused:
            # An article the main file now holds (written since phase 1) is a duplicate, not a loss.
            in_main = reader.present_in_main(sorted(set(ids) - set(carried)))
            out["already_in_main"] = in_main
            out["not_imported"] = refused - in_main
            if out["not_imported"]:
                out["not_imported_reason"] = "their analysis could no longer be carried; import the backup again to add them"
        # Checked again here, not only in phase 1: a part sealed since then could hold one of them.
        present = _present_in_parts(reader, carried)
        if present is None:
            raise PartImportError("a library part could not be read, so a duplicate could not be ruled out")
        if present:
            carried = _without(carried, present)
            out["already_present"] = len(present)
        done = 0
        for start in range(0, len(carried), PART_CAP):
            part_ids = carried[start : start + PART_CAP]
            sealed, junk = _load_one_part(shared, reader, part_ids, key, CRITERIA_VERSION, progress, done, len(carried))
            done += len(part_ids)
            out["loaded"] += len(part_ids)
            out["junk"] += junk
            out["parts"].append({"part": sealed.seg_no, "articles": len(part_ids), "junk": junk})
    except Exception as exc:
        out["not_imported"] = (len(ids) - out["loaded"] - int(out.get("already_present") or 0)
                               - int(out.get("already_in_main") or 0))
        out["error"] = type(exc).__name__
        out["not_imported_reason"] = "the import into a new library part stopped; import the backup again to add them"
        log_failure(_LOG, "an import into a new library part stopped; that part was abandoned whole", exc)
    finally:
        if reader is not None:
            reader.close()
        if shared is not None:
            try:
                if not out["not_imported"]:
                    _clear_owed(shared, batch_id)  # every article is in a part or already present: nothing is owed
                else:
                    # The record stays, rewritten with the count no part took and why: those articles are in neither
                    # file until the backup is imported again, and the record says so after this run's report is gone.
                    _note_owed(shared, batch_id, int(out["not_imported"]), out.get("not_imported_reason"))
            except Exception as exc:  # noqa: BLE001 - the record then keeps the planned count, which is the safe side
                log_failure(_LOG, "the owed-parts record could not be updated", exc, level=logging.WARNING)
            shared.close()
        if out["parts"]:
            _reopen_parts()
        try:
            from src.analytics import split_gate

            split_gate._COUNT_CACHE.clear()  # the "N not included" note counts the new parts at once, never fewer
        except Exception as exc:  # noqa: BLE001 - the note's own minute-long cache then catches up
            log_failure(_LOG, "the parts note could not be refreshed", exc, level=logging.DEBUG)
    return out


def _reopen_parts() -> None:
    """The parts just sealed join the live set (search, counts, and the next import's duplicate check)."""
    from src.database import segment_open

    try:
        segment_open.start_in_background()
    except Exception as exc:  # noqa: BLE001 - the next unlock opens them
        log_failure(_LOG, "the new library parts could not be opened yet", exc, level=logging.WARNING)


def _present_in_parts(reader: _Reader, ids: Sequence[int]) -> set[int] | None:
    """Which of ``ids`` (backup ids) have a hash some open part already holds; None when a part could not be read."""
    from src.database import segment_open

    if not segment_open.wait_started(START_WAIT_S):
        return None
    seg_set = segment_open.current_set()
    if seg_set is None:
        return None if segment_open.segments_closed() else set()
    if not seg_set._done.wait(START_WAIT_S):
        return None
    reader._ids_table(ids)
    by_hash = _ids_by_hash(reader.con.execute(
        "SELECT i.id, i.hash FROM temp.part_chunk pc JOIN inc.articles i ON i.id = pc.old"))
    hashes = list(by_hash)
    found: set[int] = set()
    for seg in seg_set.segments:
        with seg_set.borrow(seg.seg_no) as part:
            if part is None:
                return None
            found.update(_found_in(part, hashes, by_hash))
    return found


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
            _report(progress, done + i + len(chunk), total)  # a call last: the loop's back-edge stays inside the with (R163)
        if judged != len(part_ids):
            raise PartImportError("not every article of the part was screened; the part is not sealed")
        sealed = load.seal(screened_with=criteria)
    return sealed, junk


def _report(progress: Callable[[int, int], None] | None, n: int, total: int) -> None:
    if progress is None:
        return
    try:
        progress(n, total)
    except Exception as exc:  # noqa: BLE001 - reporting never stops a load
        log_failure(_LOG, "part import progress report failed", exc, level=logging.DEBUG)


def _without(ids: Sequence[int], drop: set[int]) -> list[int]:
    """``ids`` less ``drop``, in a frame of its own (a filtered comprehension inside the caller's try would leave its
    back-edge outside the cleanup, R163)."""
    return [i for i in ids if i not in drop]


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
        """The ids the carry plan still carries in full (both halves), in id order."""
        if not self.www:
            return []
        self._ids_table(ids)
        return [int(r[0]) for r in self.con.execute(
            "SELECT cp.old FROM temp.part_chunk pc JOIN temp.carry_plan cp ON cp.old = pc.old"
            " WHERE cp.kw = 1 AND cp.www = 1 ORDER BY cp.old")]

    def present_in_main(self, ids: Sequence[int]) -> int:
        """How many of ``ids`` (backup ids) the live main file holds."""
        self._ids_table(ids)
        return int(self.con.execute(
            "SELECT count(*) FROM temp.part_chunk pc JOIN inc.articles i ON i.id = pc.old"
            " WHERE EXISTS (SELECT 1 FROM temp.article_twin tw WHERE tw.old = i.id)").fetchone()[0])

    def _load_carry(self) -> None:
        """The plan rows of the chunk in ``temp.part_chunk`` (per chunk, so memory follows the chunk, not the import)."""
        self._carry = {int(r[0]): tuple(r) for r in self.con.execute(
            "SELECT cp.old, cp.source_id, cp.inputs, cp.observed_on, cp.country, cp.language, cp.top_keyword_id,"
            " cp.top_keyword_count, cp.top_keyword_tied_n, cp.www_inputs, cp.key_lang, cp.city"
            " FROM temp.part_chunk pc JOIN temp.carry_plan cp ON cp.old = pc.old")}

    def _ids_table(self, ids: Sequence[int]) -> None:
        self.con.execute("DROP TABLE IF EXISTS temp.part_chunk")
        self.con.execute("CREATE TEMP TABLE part_chunk (old INTEGER PRIMARY KEY)")
        self.con.executemany("INSERT INTO temp.part_chunk (old) VALUES (?)", [(i,) for i in ids])

    def articles(self, ids: Sequence[int]) -> list[dict]:
        from src.backup import merge as m

        self._ids_table(ids)
        self._load_carry()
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
        where = f" AND x.id IN (SELECT MIN(y.id) FROM inc.{table} y JOIN temp.part_chunk q ON q.old = y.article_id GROUP BY {group})" if group else ""  # noqa: S608  # nosec B608 # fixed table and column names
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
            " CROSS JOIN temp.carry_plan cp ON cp.old = pc.old"
            " CROSS JOIN inc.keyword_mentions im ON im.article_id = pc.old"
            " CROSS JOIN temp.carry_kw ck ON ck.old = im.keyword_id AND ck.lang = cp.key_lang"
            " ORDER BY ck.new, im.article_id"
        ):
            cp = self._carry[int(old)]
            out.append({"keyword_id": kid, "article_id": new_of[int(old)], "count": count, "first_offset": offset,
                        "observed_on": cp[3], "country": cp[4], "city": cp[11], "language": cp[5],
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


def _pair_with_main(con: Any, ids: Iterable[int]) -> None:
    """``temp.article_twin`` for the articles planned for a part: each was judged new, with a hash of its own text, before the
    swap (row 1313), but a fetch may have stored one of those texts in the main file since. A hash held there by a row whose text
    it is not says nothing, here as in the merge."""
    from src.backup import merge as m

    m._clear_identity_tables(con)
    con.execute("DROP TABLE IF EXISTS temp.part_ids")
    con.execute("CREATE TEMP TABLE part_ids (old INTEGER PRIMARY KEY)")
    con.executemany("INSERT INTO temp.part_ids (old) VALUES (?)", ((int(i),) for i in ids))
    pairs = con.execute("SELECT p.old, a.id FROM temp.part_ids p CROSS JOIN inc.articles i ON i.id = p.old"
                        " CROSS JOIN main.articles a ON a.hash = i.hash").fetchall()
    con.executemany("INSERT INTO temp.article_twin (old, new) VALUES (?, ?)",
                    [(old, new) for old, new in pairs if (row := m._local_article_row(con, "id", new)) is not None and row[3] != "bad"])
    con.execute("DROP TABLE temp.part_ids")


def _reader(main: Path, staged_corpus: Path, plan: dict, batch_id: int, key: str | None) -> _Reader:
    """A connection to the LIVE main file (read only by this module), memory temp, the backup attached as ``inc``, the
    source map loaded and the carry plan computed again."""
    from src.backup import merge as m
    from src.database.connect import attach, connect

    # Opened as an encrypting connection whenever the staged copy is keyed (R829 A2 keys it even on a plaintext install),
    # as the merge opens its own: a stdlib connection cannot ATTACH it. The main file is encrypted here (row 1109:
    # :func:`parts_refusal` refused a plaintext one before this), so ``sqlcipher_host`` never opens a plaintext main file.
    con = connect(main, key=key, read_only=True, check_same_thread=False, sqlcipher_host=m._staged_keyed(staged_corpus))
    try:
        con.isolation_level = None
        con.execute("PRAGMA temp_store = MEMORY")  # R825: never a plaintext temporary file
        attach(con, staged_corpus, "inc")
        con.execute("CREATE TEMP TABLE map_sources (old INTEGER PRIMARY KEY, new INTEGER NOT NULL)")
        con.executemany("INSERT INTO temp.map_sources (old, new) VALUES (?, ?)", sorted(plan["source_map"].items()))
        # The merge's step 1 again, on this connection: the country conversions live in its temp schema, so without them
        # every staged country column (articles, mentioned places, the carry's inputs) would be read as stored.
        from src.backup.country_codes import plan_staged_country_codes

        plan_staged_country_codes(con, schema="inc")
        results: dict[str, Any] = {}
        _pair_with_main(con, plan["ids"])
        m._plan_derived_carry(con, batch_id, results)
        carry = results.get("_derived_carry") or {}
        plan = {**plan, "_carry": carry, "_batch_id": int(batch_id)}
        return _Reader(con, plan, bool(carry.get("www_engine")))
    except BaseException:
        con.close()
        raise


__all__ = ["ENCRYPTING", "ENCRYPTION_UNFINISHED", "LOAD_REFUSED", "NOT_ENCRYPTED", "OPTION", "PART_CAP", "SINK",
           "PartImportError", "ensure_plan_table", "keyed_elsewhere", "load_library_parts", "parts_refusal", "plan_library_part"]
