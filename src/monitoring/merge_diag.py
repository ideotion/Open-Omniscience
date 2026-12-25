"""Where a merge's time and memory actually go — measured on THIS machine.

Four hypotheses about a 22-hour import died in one session because every one of
them was reasoned from an artifact instead of measured on the engine that ships.
This module exists so the next answer comes from the operator's own bundle rather
than from a script somebody has to remember to run and a file too large to send.

FIVE BLOCKS, each stating what it could not measure rather than reporting zero:

  ``engine``      the compile-time defaults that differ between the bundled
                  sqlcipher3 and the stdlib -- the fact that made every earlier
                  plaintext probe measure the opposite of production.
  ``window``      this corpus's real average row size, and the window the merge
                  will therefore derive. Read-only, sampled, bounded.
  ``sampled``     which SQL statement was in flight, from the BEAT ring. Works on
                  every run from 2026-08-06 onward, costs a capped file read, and
                  is a sampling profiler: 15 s resolution over up to 24 h.
  ``attributed``  exact per-statement seconds from the MILESTONE journal. Works
                  only on journals written BEFORE 2026-08-06, when a per-statement
                  record was still emitted -- which is precisely the 1.6 GB file
                  the field incident left behind, and the only place the answer to
                  that incident lives.
  ``probe``       a bounded synthetic INSERT..SELECT at this corpus's real row
                  size, timed and RSS-sampled with temp storage in RAM and on
                  disk. This is the measurement that named the 5 KB/row cost.

The two attribution blocks are deliberately BOTH here. They read different files
for different eras, and a session that had only the forward-looking one could not
explain the incident that motivated it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path
from typing import Any

from src.monitoring.secret_scrub import record_text

#: Bytes read per milestone journal. The field artifact was 1.6 GB and ~8.7M
#: statement records; parsing all of it costs ~90 s of CPU, which is too much to
#: spend unconditionally inside a bundle. Read a head and a tail and STATE the
#: coverage: which end matters depends on the question (the head shows what the
#: run spent its time on, the tail shows what it was doing when it stopped), so
#: keeping only one would be a bet on the failure shape.
_JOURNAL_HEAD_BYTES = 48 * 1024 * 1024
_JOURNAL_TAIL_BYTES = 16 * 1024 * 1024

#: Journals to attribute. Newest first; the rest are named, never silently ignored.
_MAX_JOURNALS = 3

#: Source bytes the synthetic probe writes per arm. Small enough to sit inside a
#: bundle, large enough that the per-row cost is well above timer noise.
_PROBE_BYTES = 48 * 1024 * 1024
_PROBE_MAX_ROWS = 40_000

#: Rows sampled to estimate the live corpus's average row size.
_SAMPLE_ROWS = 300

#: Temp directories this module creates carry this prefix so a hard kill leaves
#: something a later run can recognise and reclaim, rather than anonymous bytes
#: on the operator's disk (the P0.2 swept-prefix lesson).
_PROBE_PREFIX = ".merge-probe-"

#: Bytes the structural-walk probe builds per arm. Matched to _PROBE_BYTES so
#: the two probes cost the same order inside one bundle.
_WALK_BYTES = 48 * 1024 * 1024

#: Both walk arms are built at THIS page size. quick_check costs per page, so
#: leaving each arm to its own default made the probe compare geometry rather
#: than the codec. 16384 because that is what connect() gives a fresh encrypted
#: file (_FRESH_PAGE_SIZE), i.e. what the live corpus this predicts actually is.
_WALK_PAGE_SIZE = 16384

#: Walks per arm. One sample is not a rate: two consecutive single-shot runs of
#: this probe gave codec multipliers of 2.36 and 1.55. Odd, so the median is a
#: measured sample rather than an average of two.
_WALK_REPEATS = 3

#: The two ways an RSS reader goes blind, as NAMED constants rather than literals
#: written where they are published. A guard that asserts a *substring* of one of
#: these is a guard that breaks the next time the sentence is reworded for clarity
#: -- which is exactly what happened when "did not grow" became "did not measurably
#: grow", reddening a test about something else entirely. Tests assert identity
#: against these names, so the wording stays free to improve and the guard keeps
#: discriminating WHICH reader hit its limit, which is the part that carries meaning.
RSS_GAP_PEAK = (
    "ru_maxrss is a high-water mark that never falls and the process peak already "
    "exceeded this probe's allocation, so the delta is unobservable here "
    "(current-RSS via /proc/self/statm is unavailable on this platform)"
)
RSS_GAP_CURRENT = (
    "resident memory did not measurably grow during the insert, which means the "
    "allocation was served from memory the process already held (a freed arena is "
    "not returned to the OS), not that it allocated nothing"
)


def _rss_mb() -> float | None:
    """Peak RSS in MB, or None where it cannot be measured.

    A HIGH-WATER MARK that never falls -- only meaningful as a delta across a
    window in which nothing else grew, which is why the probe below reports the
    delta from its own immediately-preceding baseline and says so.

    ``resource`` IS UNIX-ONLY, and importing it at module scope is what broke the
    Windows lane: the import failure made this module uncollectable, pytest
    aborted the whole run at collection, and a lane whose entire job is catching
    portability problems first went blind instead. Every other use of ``resource``
    in this tree is a guarded, function-local import for exactly that reason.

    Returns None rather than 0.0 on a platform without it: an unmeasurable figure
    must read as ABSENT, never as a measurement of zero.
    """
    try:
        import resource  # Unix-only; absent on Windows
    except Exception:  # noqa: BLE001 - a missing platform module is a fact, not a failure
        return None
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KB, macOS BYTES. Both arms of the old ternary were `raw / 1024.0`,
    # so the unit branch was a no-op and macOS read 1024x high -- a copy-paste slip, not
    # a judgement call (the comment named the difference the code then ignored). The
    # discriminator is the platform, not the magnitude: a Linux process legitimately
    # above 1 GB reports ru_maxrss > 1024*1024 KB and would have taken the macOS arm.
    return (raw / 1024.0 / 1024.0) if sys.platform == "darwin" else (raw / 1024.0)


def _rss_current_mb() -> float | None:
    """CURRENT resident set size in MB, or None where it cannot be read.

    The counterpart :func:`_rss_mb` cannot provide, and the reason this exists:
    ``ru_maxrss`` is a high-water mark that NEVER FALLS, so a delta taken across a
    window only shows anything if that window pushes the process past its all-time
    peak. Inside a long test session -- or any long-lived app process that has already
    done something bigger -- a perfectly real 40 MB allocation registers as zero.

    ``/proc/self/statm`` field 2 is resident pages, and it rises AND falls, so a delta
    across a window measures that window. Linux-only; None elsewhere, and the caller
    then says so rather than publishing a zero it did not measure.
    """
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            resident_pages = int(fh.read().split()[1])
    except Exception:  # noqa: BLE001 - absent /proc is a platform fact, not a failure
        return None
    return resident_pages * os.sysconf("SC_PAGE_SIZE") / 1024.0 / 1024.0


# --------------------------------------------------------------------------- #
#  engine
# --------------------------------------------------------------------------- #
def engine_facts() -> dict[str, Any]:
    """The compile-time defaults, read rather than remembered.

    ``PRAGMA temp_store`` returns 0 meaning "the compile default", which is not
    self-describing -- you have to read ``compile_options`` to learn what 0 means.
    The bundled sqlcipher3 says TEMP_STORE=2 (MEMORY); the stdlib says 1 (FILE).
    That difference is why plaintext probes measured the opposite of production
    for as long as anyone had been running them.
    """
    out: dict[str, Any] = {}
    for name in ("sqlcipher3", "sqlite3"):
        try:
            mod = __import__(name)
            con = mod.connect(":memory:")
            try:
                opts = [r[0] for r in con.execute("PRAGMA compile_options")]
                temp = next((o for o in opts if o.startswith("TEMP_STORE=")), None)
                out[name] = {
                    "temp_store_compile_option": temp,
                    "temp_store_default": {
                        "TEMP_STORE=0": "always file",
                        "TEMP_STORE=1": "file",
                        "TEMP_STORE=2": "MEMORY",
                        "TEMP_STORE=3": "always memory",
                    }.get(temp or "", "unknown"),
                    "sqlite_version": con.execute("select sqlite_version()").fetchone()[0],
                }
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001 - an absent driver is a fact, not a failure
            out[name] = {"unavailable": record_text(exc, typed=True)}
    out["note"] = (
        "The merge sets PRAGMA temp_store explicitly: FILE on a plain working copy, where the "
        "default (MEMORY) would hold every statement journal and temp table in RAM, unbounded "
        "by cache_size; MEMORY on an encrypted one, because the sorter's spill file is written "
        "in the clear."
    )
    return out


# --------------------------------------------------------------------------- #
#  window
# --------------------------------------------------------------------------- #
def window_facts(db_path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """This corpus's real average article size, and the window it implies.

    Read-only and sampled. Reported because the window is derived rather than
    fixed: an operator seeing "20,000 ids" has no way to know whether that is
    180 MB or 950 MB of work on THEIR corpus, which is the whole reason the
    bound is denominated in bytes.
    """
    from src.backup.merge import _MERGE_WINDOW_BYTES, _MERGE_WINDOW_MAX_IDS, _MERGE_WINDOW_MIN_IDS

    out: dict[str, Any] = {
        "budget_bytes": _MERGE_WINDOW_BYTES,
        "min_ids": _MERGE_WINDOW_MIN_IDS,
        "max_ids": _MERGE_WINDOW_MAX_IDS,
    }
    try:
        from src.backup.sqlite_backup import live_db_path
        from src.database.connect import connect

        path = Path(db_path) if db_path is not None else live_db_path()
        if not Path(path).exists():
            out["measured"] = None
            out["reason"] = "no corpus at the live path yet"
            return out
        con = connect(path)
        try:
            row = con.execute(
                "SELECT COUNT(*), AVG(n) FROM (SELECT LENGTH(CAST(COALESCE(content,'') AS BLOB))"  # nosec B608 # the only interpolation is _SAMPLE_ROWS, a module-level int constant; no caller input reaches this string
                " + LENGTH(CAST(COALESCE(title,'') AS BLOB)) AS n FROM articles"
                f" ORDER BY id DESC LIMIT {int(_SAMPLE_ROWS)})"
            ).fetchone()
            sampled, avg = int(row[0] or 0), float(row[1] or 0.0)
            total = int(con.execute("SELECT COUNT(*) FROM articles").fetchone()[0] or 0)
        finally:
            con.close()
        out["articles"] = total
        out["sampled_rows"] = sampled
        if sampled == 0 or avg <= 0:
            out["measured"] = None
            out["reason"] = "no articles to sample"
            return out
        out["avg_article_bytes"] = round(avg)
        ids = int(_MERGE_WINDOW_BYTES / avg)
        out["derived_window_ids"] = max(_MERGE_WINDOW_MIN_IDS, min(_MERGE_WINDOW_MAX_IDS, ids))
        out["note"] = (
            "sampled from the NEWEST rows, so a corpus whose article size has drifted over "
            "time is represented by its recent shape; the merge itself samples three blocks "
            "spread across the incoming id range"
        )
    except Exception as exc:  # noqa: BLE001 - a diagnostic degrades, it never raises
        out["measured"] = None
        out["reason"] = record_text(exc, typed=True)
    return out


# --------------------------------------------------------------------------- #
#  sampled attribution -- from the BEAT ring (every run, cheap, capped)
# --------------------------------------------------------------------------- #
def sampled_statements(max_runs: int = _MAX_JOURNALS) -> dict[str, Any]:
    """Which statement was in flight, sampled from the capped beat ring.

    A sampling profiler, and reported as one: the beat fires every 15 s, so the
    share of beats a statement holds is proportional to the time it owned, and a
    statement that never spans a sample interval CANNOT appear here. That is a
    real limitation and it is the right trade -- the alternative (a record per
    statement) is what wrote 1.6 GB and stopped the app booting.

    ``max_sql_s`` is the strongest single number in this block: it is how long
    ONE run of that statement had been going at the moment it was sampled, so a
    four-hour statement is visible even if it was sampled only once.
    """
    from src.backup.runlog import run_logs_dir

    out: dict[str, Any] = {"resolution_s": 15.0, "runs": []}
    try:
        d = run_logs_dir()
        beats = sorted(d.glob("*.beat.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception as exc:  # noqa: BLE001
        return {"unavailable": record_text(exc, typed=True)}
    if not beats:
        return {**out, "note": "no beat files yet — nothing has run since this build"}

    for p in beats[:max_runs]:
        seen: Counter[str] = Counter()
        longest: dict[str, float] = {}
        total = with_sql = 0
        clean: dict[str, str] = {}  # each distinct label is checked once, not once per beat
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    total += 1
                    if '"sql"' not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except Exception:  # noqa: BLE001 - a truncated tail on a killed run
                        continue
                    sql = r.get("sql")
                    if not sql:
                        continue
                    # A beat file or journal may hold a label with a passphrase in it (the merge cut the label before any check could see it, and an older build wrote it unchecked); the label is checked BEFORE it becomes
                    # a key (keys are not walked by a value check) and before the bundle carries it.
                    if not isinstance(sql, str):
                        sql = str(sql)
                    if sql not in clean:
                        clean[sql] = _sql_masked(sql)
                    sql = clean[sql]
                    with_sql += 1
                    seen[sql] += 1
                    s = r.get("sql_s")
                    if isinstance(s, (int, float)):
                        longest[sql] = max(longest.get(sql, 0.0), float(s))
        except Exception as exc:  # noqa: BLE001
            out["runs"].append({"run": p.name, "unavailable": record_text(exc, typed=True)})
            continue
        rows = [
            {
                "sql": sql,
                "beats": n,
                "approx_seconds": round(n * 15.0),
                "max_sql_s": round(longest.get(sql, 0.0), 1),
            }
            for sql, n in seen.most_common(12)
        ]
        out["runs"].append({
            "run": p.name.replace(".beat.jsonl", ""),
            "beats_total": total,
            "beats_with_a_statement": with_sql,
            "statements": rows,
            **({} if with_sql else {
                "note": "no statement was ever in flight at a sample — either no merge ran, "
                        "or every statement finished inside one 15 s interval"
            }),
        })
    if len(beats) > max_runs:
        out["not_read"] = [p.name for p in beats[max_runs:]]
    return out


# --------------------------------------------------------------------------- #
#  exact attribution -- from PRE-2026-08-06 milestone journals
# --------------------------------------------------------------------------- #
def _attribute(path: Path) -> dict[str, Any]:
    """Per-statement seconds from consecutive ``merge_statement_begin`` records.

    Each record is stamped ``el_s`` as its statement BEGINS, so statement N ends
    when N+1 begins: consecutive records give every statement's duration, not
    only the four that crossed the 30 s durable bar. Bounded head+tail, with the
    covered span reported so a partial read can never read as a whole one.
    """
    size = path.stat().st_size
    chunks: list[bytes] = []
    with open(path, "rb") as fh:
        chunks.append(fh.read(_JOURNAL_HEAD_BYTES))
        if size > _JOURNAL_HEAD_BYTES + _JOURNAL_TAIL_BYTES:
            fh.seek(size - _JOURNAL_TAIL_BYTES)
            chunks.append(fh.read(_JOURNAL_TAIL_BYTES))

    # Plain dicts, not Counter: these accumulate SECONDS (float), and Counter is
    # int-valued by contract -- silently truncating fractional statement times.
    total: dict[str, float] = {}
    count: dict[str, int] = {}
    clean: dict[str, str] = {}  # each distinct label is checked once (see sampled_statements)
    last: dict | None = None
    spans: list[tuple[float, float]] = []
    for blob in chunks:
        prev_lab: str | None = None
        prev_el: float | None = None
        lo: float | None = None
        hi: float | None = None
        for line in blob.decode("utf-8", errors="replace").splitlines():
            if '"merge_statement' not in line:
                continue
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001 - a clipped first/last line of a chunk
                continue
            if r.get("ev") != "merge_statement_begin":
                continue
            el, lab = r.get("el_s"), str(r.get("sql") or "?")
            if not isinstance(el, (int, float)):
                continue
            if lab not in clean:
                clean[lab] = _sql_masked(lab)
            lab = clean[lab]
            if lo is None:
                lo = el
            hi = el
            if prev_lab is not None and prev_el is not None:
                # Never attribute across the head/tail gap: the elapsed distance
                # there is hours of unread records, not one statement's duration.
                total[prev_lab] = total.get(prev_lab, 0.0) + max(0.0, el - prev_el)
                count[prev_lab] = count.get(prev_lab, 0) + 1
            prev_lab, prev_el = lab, el
            last = r
        if lo is not None and hi is not None:
            spans.append((lo, hi))

    rows = [
        {
            "sql": lab,
            "seconds": round(sec, 1),
            "hours": round(sec / 3600.0, 2),
            "n": count[lab],
            "avg_s": round(sec / max(count[lab], 1), 3),
        }
        for lab, sec in sorted(total.items(), key=lambda kv: kv[1], reverse=True)[:15]
    ]
    return {
        "file": path.name,
        "file_bytes": size,
        "bytes_read": sum(len(c) for c in chunks),
        "complete": size <= _JOURNAL_HEAD_BYTES + _JOURNAL_TAIL_BYTES,
        "covered_spans_el_s": [[round(a, 1), round(b, 1)] for a, b in spans],
        "statements_by_time": rows,
        "last_statement_begun": _record_masked(last),
    }


#: The longest statement label kept after the mask (the merge cuts its labels at 120 characters; ``<x>`` can make one longer).
_SQL_LABEL_KEEP = 400


def _sql_masked(label: str) -> str:
    """Row 831: a statement label as the Diagnostics zip carries it, through the same vocabulary mask as ``run-journal.json``'s
    beats (``vocab_mask.masked(sql=True)``): the schema's names and SQL keywords stay, a quoted value or a path does not. The
    held passphrases are checked by the mask as before."""
    from src.monitoring.vocab_mask import masked

    return masked(label, sql=True, limit=_SQL_LABEL_KEEP)


def _record_masked(rec: Any) -> Any:
    """Row 831: a legacy ``merge_statement_begin`` line: numbers kept, its ``sql`` masked as a statement, any other text masked."""
    from src.monitoring.vocab_mask import masked

    if not isinstance(rec, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in rec.items():
        if isinstance(v, str):
            out[str(k)] = _sql_masked(v) if k == "sql" else masked(v, limit=200)
        elif v is None or isinstance(v, bool | int | float):
            out[str(k)] = v
    return out


def attributed_statements(max_runs: int = _MAX_JOURNALS) -> dict[str, Any]:
    """Exact attribution over journals that still carry per-statement records.

    Only journals written before 2026-08-06 have them: the per-statement
    milestone was retired that day for writing 1.6 GB in one run and leaving the
    app unable to boot. So this block is EMPTY on a healthy modern run, and that
    is not a defect -- ``sampled`` is the forward-looking instrument. It stays
    because the run that motivated all of this left exactly such a journal.
    """
    from src.backup.runlog import run_logs_dir

    try:
        d = run_logs_dir()
        cands = [p for p in d.glob("*.jsonl") if not p.name.endswith(".beat.jsonl")]
    except Exception as exc:  # noqa: BLE001
        return {"unavailable": record_text(exc, typed=True)}

    # Cheapest possible filter: only files that mention a statement record at all.
    hits: list[Path] = []
    for p in sorted(cands, key=lambda q: q.stat().st_size, reverse=True):
        try:
            with open(p, "rb") as fh:
                if b'"merge_statement' in fh.read(2 * 1024 * 1024):
                    hits.append(p)
        except Exception:  # noqa: BLE001
            continue
        if len(hits) >= max_runs:
            break
    if not hits:
        return {
            "runs": [],
            "note": (
                "no journal carries per-statement records. Expected on any run from "
                "2026-08-06 onward — the per-statement milestone was retired that day. "
                "See the 'sampled' block, which is the forward-looking instrument."
            ),
        }
    return {"runs": [_attribute(p) for p in hits]}


# --------------------------------------------------------------------------- #
#  the synthetic cost probe
# --------------------------------------------------------------------------- #
def _sweep(root: Path) -> list[str]:
    """Reclaim leftovers from a hard-killed probe. Named, never silent."""
    gone: list[str] = []
    try:
        for p in root.glob(_PROBE_PREFIX + "*"):
            try:
                shutil.rmtree(p, ignore_errors=True)
                gone.append(p.name)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return gone


def _probe_arm(work: Path, rows: int, body: bytes, temp_store: str) -> dict[str, Any]:
    """One INSERT..SELECT of ``rows`` rows with the FTS trigger live."""
    import sqlite3 as drv

    try:
        import sqlcipher3 as drv  # type: ignore[no-redef]  # noqa: F811
    except Exception:  # noqa: BLE001 - plaintext is a valid, stated fallback
        pass

    src, dst = work / f"src-{temp_store}.db", work / f"dst-{temp_store}.db"
    text = body.decode("utf-8", errors="replace")
    con = drv.connect(str(src))
    con.isolation_level = None
    con.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, hash TEXT)")
    con.execute("BEGIN")
    con.executemany(
        "INSERT INTO articles (title, content, hash) VALUES (?, ?, ?)",
        [(f"t{i}", text, f"{i:064d}") for i in range(rows)],
    )
    con.execute("COMMIT")
    con.close()

    d = drv.connect(str(dst))
    d.isolation_level = None
    d.execute(f"PRAGMA temp_store={temp_store}")
    d.execute("PRAGMA cache_size=-262144")
    d.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, title TEXT, content TEXT, hash TEXT)")
    d.execute("CREATE UNIQUE INDEX idx_article_hash ON articles(hash)")
    d.execute("CREATE VIRTUAL TABLE article_fts USING fts5(title, content, content='articles',"
              " content_rowid='id')")
    d.execute("CREATE TRIGGER ai AFTER INSERT ON articles BEGIN INSERT INTO"
              " article_fts(rowid, title, content) VALUES (new.id, new.title, new.content); END")
    d.execute(f"ATTACH DATABASE '{src}' AS inc")
    # Prefer CURRENT RSS, which rises and falls, over the ru_maxrss high-water mark,
    # which never falls and therefore reports 0 for any window that does not exceed
    # everything the process has ever done. Both are recorded so the reader knows which
    # question the number answers.
    rss_method = "current" if _rss_current_mb() is not None else "peak"
    _rss = _rss_current_mb if rss_method == "current" else _rss_mb
    base = _rss()
    t0 = time.monotonic()
    d.execute("BEGIN IMMEDIATE")
    # A timing simulation of the shape of that INSERT over a scratch copy, never a merge: it checks no hash (row 1313 does).
    d.execute("INSERT INTO articles (title, content, hash) SELECT i.title, i.content, i.hash"
              " FROM inc.articles i WHERE NOT EXISTS"
              " (SELECT 1 FROM articles m WHERE m.hash = i.hash)")
    peak = _rss()
    d.execute("COMMIT")
    el = time.monotonic() - t0
    d.close()
    out: dict[str, Any] = {
        "temp_store": temp_store,
        "rows": rows,
        "seconds": round(el, 2),
        "rows_per_s": round(rows / el) if el > 0 else None,
    }
    if base is None or peak is None:
        # The TIMING half is still a real measurement and is reported; the memory
        # half is absent, and says so. Reporting 0 here would be a measurement of
        # zero allocation -- the opposite of "we could not look".
        out["rss"] = None
        out["rss_unavailable"] = "resource.getrusage is Unix-only (absent on this platform)"
        return out
    delta = peak - base
    # PRECISION IS PART OF THE GUARD. The branch below refuses a fabricated 0.0 when
    # nothing was measured -- but it tests the RAW delta, while the number PUBLISHED
    # is the ROUNDED one, and rounding manufactures the same zero out of a real
    # measurement: at ~12k rows a 0.4 MB delta is 0.034 KB/row, which one decimal
    # place prints as 0.0 while `delta > 0` keeps the gap branch shut. CI hit exactly
    # that. Three places keep a real delta real (a 0.05 MB delta still prints
    # 0.004); anything that STILL prints as zero was genuinely not measurable and
    # falls through to the gap below, which is now decided on the published value
    # rather than on a number the reader never sees.
    _kb = (delta * 1024 / rows) if rows else None
    out.update({
        "rss_method": rss_method,
        "rss_before_mb": round(base),
        "rss_peak_mb": round(peak),
        "rss_delta_mb": round(delta),
        "kb_per_row": round(_kb, 3) if _kb is not None else None,
    })
    if delta <= 0 or out["kb_per_row"] == 0.0:
        # A NON-POSITIVE delta does not mean the insert allocated nothing. It means the
        # allocation was invisible to this instrument, and BOTH readers have a way of
        # going blind:
        #
        #   peak     ru_maxrss never falls, so a window that does not exceed everything
        #            the process has ever done registers as zero.
        #   current  RSS only grows when the allocator asks the OS for more. After a
        #            large free, glibc keeps the pages in its arena, so the next tens of
        #            megabytes are served without RSS moving at all.
        #
        # Publishing 0.0 KB/row in either case is a fabricated measurement in exactly the
        # situation where nothing was measured -- the mistake `_rss_mb`'s own docstring
        # warns about one level down. State the gap and which reader hit its limit.
        # (CI found this: the first cut guarded only the peak path, and the current path
        # then reported the same zero for the second reason.)
        out["kb_per_row"] = None
        out["kb_per_row_unavailable"] = (
            RSS_GAP_PEAK if rss_method == "peak" else RSS_GAP_CURRENT
        )
    return out


def cost_probe(avg_row_bytes: int | None = None) -> dict[str, Any]:
    """Measure the per-row cost of a merge-shaped insert, at THIS corpus's row size.

    Bounded to ``_PROBE_BYTES`` of source data per arm, so the cost is the same
    on every corpus even though the row size is not.

    THE MEMORY ARM IS ORDER-DEPENDENT AND SAYS SO: ``ru_maxrss`` is a process
    high-water mark that never falls, so the SECOND arm can only report a delta
    if it exceeds the first. MEMORY runs first for exactly that reason -- if FILE
    ran first, MEMORY's real cost would still show, but FILE's zero would be
    unprovable. A FILE delta of 0 here means "did not exceed the MEMORY arm's
    peak", which is the claim being made, not "allocated nothing".
    """
    from src.paths import data_dir

    out: dict[str, Any] = {}
    avg = int(avg_row_bytes or 4096)
    avg = max(256, min(262_144, avg))
    rows = max(500, min(_PROBE_MAX_ROWS, _PROBE_BYTES // avg))
    body = (b"lorem ipsum dolor sit amet consectetur adipiscing elit " * 4096)[:avg]

    root = data_dir()
    swept = _sweep(root)
    work = root / f"{_PROBE_PREFIX}{os.getpid()}"
    try:
        work.mkdir(parents=True, exist_ok=True)
        out["row_bytes"] = avg
        out["rows_per_arm"] = rows
        out["source_bytes_per_arm"] = rows * avg
        out["arms"] = [
            _probe_arm(work, rows, body, "MEMORY"),
            _probe_arm(work, rows, body, "FILE"),
        ]
        out["note"] = (
            "MEMORY runs first deliberately: peak RSS never falls, so a later arm's delta "
            "is only meaningful when it EXCEEDS an earlier one. Read FILE's delta as 'did "
            "not exceed the MEMORY arm', not as 'allocated nothing'."
        )
    except Exception as exc:  # noqa: BLE001 - a probe that cannot run says so
        out["unavailable"] = record_text(exc, typed=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if swept:
        out["swept_leftovers"] = swept
    return out


# --------------------------------------------------------------------------- #
#  the structural-walk probe
# --------------------------------------------------------------------------- #
def _drop_page_cache(path: Path) -> bool:
    """Ask the kernel to forget this file's pages. True if it was asked.

    Without this the probe would time its own write cache and report a memory
    bandwidth figure dressed as a disk one. ``POSIX_FADV_DONTNEED`` needs no
    privileges but does need the dirty pages flushed first, hence the fsync.
    Linux-only; elsewhere the caller says the cache was not dropped rather than
    pretending it was.
    """
    if not hasattr(os, "posix_fadvise"):
        return False
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
        return True
    except Exception:  # noqa: BLE001 - a hint the kernel declined is not a failure
        return False


def _walk_arm(path: Path, *, key: str | None) -> dict[str, Any]:
    """Build a database of known size, then time ``PRAGMA quick_check`` over it.

    BOTH ARMS ARE PINNED TO THE SAME PAGE SIZE, and that is not tidiness. A first
    cut let each arm take its own default -- and ``connect`` gives a fresh
    ENCRYPTED file ``_FRESH_PAGE_SIZE`` (16384, DB-10 1b) while a fresh plaintext
    one takes SQLite's 4096. So the two arms walked 670 large pages against 2255
    small ones, quick_check's cost tracks pages rather than bytes, and the
    resulting "codec multiplier" came out at 0.81: encryption measured as making
    the walk FASTER. Geometry wearing the costume of the codec.
    """
    from src.database.connect import connect as db_connect

    body = (b"lorem ipsum dolor sit amet consectetur adipiscing elit " * 4096)[:4096]
    con = db_connect(
        path, key=key, create_encrypted=key is not None, cipher_page_size=_WALK_PAGE_SIZE
    )
    try:
        # ORDER IS LOAD-BEARING, and each step earns its line. `connect` has
        # already created the file, so PRAGMA page_size alone is accepted and
        # silently ignored -- it takes effect on the next VACUUM, which is
        # instantaneous here because the database is empty. And it must happen
        # BEFORE journal_mode=WAL, since WAL refuses a page-size change outright.
        # Getting this wrong is not loud: the arm simply stays at 4096 and the
        # comparison quietly measures geometry again.
        con.execute(f"PRAGMA page_size = {_WALK_PAGE_SIZE}")
        con.execute("VACUUM")
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body BLOB)")
        con.execute("BEGIN")
        con.executemany(
            "INSERT INTO t (body) VALUES (?)",
            ((body,) for _ in range(_WALK_BYTES // len(body))),
        )
        con.execute("COMMIT")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()

    size = path.stat().st_size
    # REPEATED, because one sample is not a rate. Two consecutive single-shot runs
    # of this probe produced multipliers of 2.36 and 1.55 -- a 50% spread on the
    # very number an operator would multiply their import estimate by. Build once,
    # walk several times with the cache dropped before each, and publish the median
    # WITH the spread so the noise is visible rather than rounded away.
    samples: list[float] = []
    geometry: dict[str, int] = {}
    verdict = "not run"
    dropped = False
    for _ in range(_WALK_REPEATS):
        dropped = _drop_page_cache(path)
        con = db_connect(path, key=key, cipher_page_size=_WALK_PAGE_SIZE)
        try:
            if not geometry:
                # int() the read-backs: some sqlcipher3 builds return PRAGMA values
                # as TEXT, and the recorded lesson is that an un-coerced read-back
                # reads as a perfectly plausible value right up to the moment it is
                # used in arithmetic. (Hit live while building this: "16384" * 670.)
                geometry = {
                    "page_size": int(con.execute("PRAGMA page_size").fetchone()[0]),
                    "page_count": int(con.execute("PRAGMA page_count").fetchone()[0]),
                }
            t0 = time.monotonic()
            verdict = con.execute("PRAGMA quick_check").fetchone()[0]
            samples.append(time.monotonic() - t0)
        finally:
            con.close()

    samples.sort()
    seconds = samples[len(samples) // 2]
    out: dict[str, Any] = {
        "bytes": size,
        "seconds": round(seconds, 3),
        "seconds_min": round(samples[0], 3),
        "seconds_max": round(samples[-1], 3),
        "walks": len(samples),
        "quick_check": verdict,
        "page_cache_dropped": dropped,
        **geometry,
    }
    # A rate is the portable form, but only when there was enough time to divide
    # by. Below the timer's own resolution it would be an artefact, not a
    # measurement -- so it is an absent number with its reason, never a big one.
    if seconds >= 0.05:
        out["mb_per_s"] = round(size / 1024.0 / 1024.0 / seconds, 1)
    else:
        out["mb_per_s"] = None
        out["mb_per_s_unavailable"] = (
            f"the walk finished in {seconds:.3f}s, at or below this timer's useful "
            "resolution -- a rate divided out of it would be an artefact"
        )
    return out


def codec_multiplier(plain: dict, enc: dict) -> dict[str, Any]:
    """How much slower the encrypted walk was -- or why that cannot be said.

    A SEPARATE, PURE function because its refusal is the load-bearing half and a
    refusal buried inside a probe that builds real files is a refusal nobody tests.

    COMPARABILITY IS PART OF THE MEASUREMENT, not an assumption. ``quick_check``
    costs per PAGE, so two arms built at different page sizes are not running the
    same operation -- and this is not hypothetical: it is exactly the bug the first
    version of this probe shipped with. ``connect`` gives a fresh encrypted file
    16384-byte pages and a fresh plaintext one 4096, so the arms walked 670 large
    pages against 2255 small ones and the ratio came out at **0.81** -- encryption
    measured as making the walk faster. A ratio over incomparable arms is worse
    than no ratio, because it looks like a finding.
    """
    p, e = plain.get("mb_per_s"), enc.get("mb_per_s")
    ps, es = plain.get("page_size"), enc.get("page_size")
    if ps is None or es is None or ps != es:
        return {
            "codec_multiplier": None,
            "codec_multiplier_unavailable": (
                f"the arms are not comparable -- page sizes {ps} vs {es}, and "
                "quick_check costs per page, so a ratio would describe geometry "
                "rather than the codec"
            ),
        }
    if not p or not e:
        return {
            "codec_multiplier": None,
            "codec_multiplier_unavailable": (
                "an arm produced no rate, so a ratio would be invented rather "
                "than measured"
            ),
        }
    return {
        "codec_multiplier": round(p / e, 2),
        "codec_multiplier_method": (
            "plaintext MB/s divided by encrypted MB/s, medians of "
            f"{_WALK_REPEATS} walks each over ~{_WALK_BYTES // (1024 * 1024)} MiB "
            f"at an identical {ps}-byte page size, page cache dropped before every "
            "walk. A RATIO rather than a rate: this probe is small enough to fit in "
            "the page cache and the field's corpus is not, so an absolute MB/s here "
            "would be an upper bound wearing the costume of a forecast. Both arms "
            "share this regime, so it cancels. For the same reason the multiplier "
            "itself is likely an UPPER bound at field scale, where I/O takes a "
            "larger share and the codec a smaller one"
        ),
    }


def walk_probe() -> dict[str, Any]:
    """How fast this machine walks a database's pages, plaintext vs encrypted.

    WHY THIS EXISTS. ``PRAGMA quick_check`` is run twice per queued backup and
    both runs are invisible in advance: ``prepare_staged:validate`` walks the
    incoming staged corpus (PLAINTEXT by design) and ``verify_copy`` walks the
    merged working copy (which preserves the live at-rest state, so ENCRYPTED on
    an encrypted corpus). The first has been measured in the field at 1,839-2,414
    s; the second never has, because no import has yet survived long enough to
    reach it.

    WHAT IT REPORTS, AND WHY IT IS A RATIO. The headline is
    ``codec_multiplier`` -- how much slower the same walk is through the
    SQLCipher codec -- and not the absolute rates, deliberately. A probe small
    enough to sit in a diagnostics bundle is small enough to fit in the page
    cache, and the field's file is far larger than RAM: the recorded lesson is
    that a probe's SCALE is part of the lookalike, and an absolute MB/s measured
    here would be an upper bound presented as a prediction. A ratio survives that,
    because both arms are measured in the same regime and the regime cancels.

    So the honest use is: take the field's own measured ``validate`` rate, apply
    this multiplier, and scale by ``working_copy_bytes / staged_bytes``. The
    absolute rates are reported too, but as inputs to the ratio rather than as
    forecasts -- ``fits_in_page_cache_hint`` is there so nobody mistakes one for
    the other.

    ⚠ AMENDED 2026-09-07 -- THE MULTIPLIER IS A WARM-CACHE NUMBER AND THE RECIPE
    ABOVE OVER-STATES. Re-measured independently at 2 and 4 GiB on the real engine,
    n=3 per configuration (``docs/design/IMPORT_PERFORMANCE_2026-08-08.md`` §5b):
    the ratio reproduces this probe's 2.40 while the pages are in RAM (**2.34x /
    2.57x**) and falls to **1.29x / 1.39x** once the walk is disk-bound. The
    mechanism is a separate, correct ruling -- a staged corpus is exported plaintext
    and gets SQLite's 4096 default, while an encrypted store created under DB-10 §1b
    is 16384, so the encrypted arm does a QUARTER as many reads, four times as
    large, and once I/O dominates that pays for most of the codec. The field's
    ``validate`` rate (17 MB/s on a 32 GB artifact) is as disk-bound as a number
    gets, so multiplying it by this ratio over-states the encrypted walk by about
    1.8x. Treat the multiplier as an UPPER BOUND on the codec's share, and prefer a
    real ``verify:quick_check`` sub-timing the moment one exists. A ratio survives a
    regime change only when BOTH arms stay in the same regime.

    The encrypted arm is SKIPPED WITH ITS REASON where sqlcipher3 is absent. A
    fabricated multiplier would be worse than no multiplier, since the whole
    point is to predict a cost nobody has yet observed.
    """
    from src.paths import data_dir

    root = data_dir()
    swept = _sweep(root)
    work = root / f"{_PROBE_PREFIX}walk-{os.getpid()}"
    out: dict[str, Any] = {}
    try:
        work.mkdir(parents=True, exist_ok=True)
        out["plaintext"] = _walk_arm(work / "plain.db", key=None)
        try:
            out["encrypted"] = _walk_arm(work / "enc.db", key="oo-walk-probe-key")
        except Exception as exc:  # noqa: BLE001
            out["encrypted"] = {
                "skipped": (
                    "no encrypted walk on this install "
                    f"({record_text(exc, typed=True)})"
                )
            }

        out.update(codec_multiplier(out["plaintext"], out.get("encrypted", {})))

        # The number that says how far to trust the absolute rates. NOT a verdict:
        # it states the comparison and lets the reader draw it.
        with suppress(Exception):
            out["fits_in_page_cache_hint"] = {
                "probe_bytes": _WALK_BYTES,
                "mem_available_bytes": _mem_available_bytes(),
                "note": (
                    "a walk over a file that fits in available memory measures RAM, "
                    "not the disk-bound regime a multi-GB corpus is walked in"
                ),
            }
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if swept:
        out["swept_leftovers"] = swept
    return out


def _mem_available_bytes() -> int | None:
    """MemAvailable in bytes, or None where it cannot be read."""
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except Exception:  # noqa: BLE001 - absent /proc is a platform fact
        return None
    return None


# --------------------------------------------------------------------------- #
#  the report
# --------------------------------------------------------------------------- #
def merge_diagnostics(*, probe: bool = True) -> dict[str, Any]:
    """The whole picture, with every block degrading independently.

    One failing block must never cost the others: this report exists because a
    24-hour import failed and the evidence was unreadable, and a diagnostic that
    is all-or-nothing reproduces exactly that.
    """
    def safe(name: str, fn) -> Any:  # noqa: ANN001
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            return {"block_ok": False, "error": record_text(exc, typed=True)}

    win = safe("window", window_facts)
    avg = win.get("avg_article_bytes") if isinstance(win, dict) else None
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "engine": safe("engine", engine_facts),
        "window": win,
        "sampled": safe("sampled", sampled_statements),
        "attributed": safe("attributed", attributed_statements),
        "probe": (
            safe("probe", lambda: cost_probe(avg))
            if probe
            else {"skipped": "probe=0 — pass probe=1 to measure the per-row cost here"}
        ),
        # Gated on the same flag: this one also builds and walks real files, so a
        # caller that asked for a cheap report must not silently get an expensive
        # one. Its own block, because it answers a different question from
        # cost_probe -- that one measures INSERT cost per row, this one measures
        # the page-WALK cost that both integrity checks pay.
        "walk": (
            safe("walk", walk_probe)
            if probe
            else {"skipped": "probe=0 — pass probe=1 to measure the walk rate here"}
        ),
    }
