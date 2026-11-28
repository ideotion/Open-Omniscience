"""Deletes that reach into every segment file (R826 stage 4b, docket row 409).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A source's articles may sit in the shared file AND in any segment, and no transaction spans two files (R826 §2). A source
delete therefore runs in four steps, all under the single-writer gate:

1. Every registered segment is opened for writing, with every check the opener makes. If ONE cannot be (missing, held,
   damaged, being loaded, the switch off), the delete is REFUSED with "segment N unavailable" and nothing is written
   anywhere: not the shared file, not any segment.
2. The keyword-counter shifts the segment rows will cause are read from every segment, as the shared delete reads its own
   (non-quarantined articles only, row 429), and one INTENT is committed to the shared file: the source id, those shifts and
   the segments. From then on the source is being deleted: no segment write may add a row naming it.
3. Each segment deletes the source's rows in a transaction of its own (``secure_delete`` and the search indexes'
   ``secure-delete``, so the freed pages and the index keep none of the deleted text), raising its generation.
4. One shared-file transaction moves the counters by the shared articles (as before) and by the stored shifts, deletes the
   source, removes the intent and bumps the corpus epoch strictly.

A crash, or a segment that becomes unavailable, after step 2 leaves the intent: the delete is then PENDING, never refused and
never half-applied to one segment (each segment's step is one transaction, and repeating it deletes nothing more). It is
finished by :func:`finish_pending` (the next writer start, before any ingest) or by the next delete of the same source. The
counters stay exact because the shifts were read before any row went.

THE INTENT NEVER ACTS IN ANOTHER COPY OF THE CORPUS. It is bound to the shared file's (device, inode) and to the source's
own row (id, domain, name). A whole-file copy restored elsewhere carries ``derived_meta``; there the binding does not match,
nothing is finished automatically, and the source shows "deletion pending" until a person deletes it again, which re-reads
every segment from scratch. (A merge restore never carries ``derived_meta``: ``backup.merge._MERGE_NOT_CARRIED``.)

The intent holds ids and counts only: no title, no text, no path.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from src.database.segment_open import SegmentUnavailable
from src.database.segments import Segment, SegmentError
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: The ``derived_meta`` key of a pending source delete: this prefix and the source id.
INTENT_PREFIX = "segment_delete.source."
_INTENT_VERSION = 1
#: Ids per ``IN (...)`` list, under SQLite's 999 bound-parameter floor.
_CHUNK = 900


class SourceDeleteRefused(SegmentError):
    """A source delete refused before anything was written: segment ``seg_no`` could not be opened for ``reason``."""

    def __init__(self, seg_no: int, reason: str) -> None:
        super().__init__(f"segment {seg_no} unavailable")
        self.seg_no = seg_no
        self.reason = reason


class SourceDeletePending(SegmentError):
    """A source delete that has started and could not finish yet: segment ``seg_no`` is unavailable for ``reason``. Its
    intent stays, and it is finished later; nothing is half-applied to any segment."""

    def __init__(self, seg_no: int | None, reason: str) -> None:
        super().__init__("deletion pending" if seg_no is None else f"deletion pending: segment {seg_no} unavailable")
        self.seg_no = seg_no
        self.reason = reason


@dataclass(frozen=True)
class Pending:
    """What the sources list says about a source whose delete has started and not finished."""

    source_id: int
    seg_no: int | None  # the segment last found unavailable, when one was
    reason: str  # "unavailable", "interrupted" (nothing is unavailable now; the next writer start finishes it) or "other_copy"


# --- the registry and the segments ----------------------------------------------------------------------------------------


class _SessionCon:
    """The session's own connection, read through the plain ``execute(sql, params).fetchall()`` the registry reads use."""

    def __init__(self, session: Any) -> None:
        self._c = session.connection()

    def execute(self, sql: str, params: tuple = ()) -> Any:
        return self._c.exec_driver_sql(sql, params)


def segments_to_reach(session: Any) -> list[Segment]:
    """The registered segment files a delete must reach: every row but segment 0 and the abandoned ones (whose files were
    never complete and hold no row anyone reads)."""
    from src.database.segments import registry

    return [s for s in registry(_SessionCon(session)) if not s.implicit and s.seg_no >= 1 and s.state != "abandoned"]


def _open_for_delete(seg: Segment, key: str | None) -> Any:
    """A checked read-write connection to ``seg``, or :class:`SegmentUnavailable`. A reserved row is a bulk load in progress
    (its rows are not readable yet, and could name the source): it counts as unavailable, "in_use"."""
    from src.database import segment_open, segment_write

    try:
        segment_open.require_writes()
    except SegmentError:
        # A registry that names segments, in a build that writes none: deleting would leave their rows naming nothing.
        raise SegmentUnavailable(seg.seg_no, "unreadable") from None
    if seg.state not in ("open", "closed"):
        raise SegmentUnavailable(seg.seg_no, "in_use")
    con = segment_write._open_read_write(seg, key)
    try:
        con.execute("PRAGMA secure_delete = ON")  # freed pages are zeroed: a deleted article leaves no text behind
    except BaseException:
        con.close()
        raise
    return con


def _close_all(cons: Iterable[tuple[Segment, Any]]) -> None:
    for _seg, con in cons:
        try:
            con.close()
        except Exception as exc:  # noqa: BLE001 - a close failure changes nothing written; the text stays in the debug log
            log_failure(_LOG, "a corpus segment's delete connection did not close cleanly", exc, level=logging.DEBUG)


def _open_all(segs: list[Segment], key: str | None) -> list[tuple[Segment, Any]]:
    cons: list[tuple[Segment, Any]] = []
    try:
        for seg in segs:
            cons.append((seg, _open_for_delete(seg, key)))
    except BaseException:
        _close_all(cons)
        raise
    return cons


def _child_tables(con: Any) -> list[str]:
    """The segment tables holding rows of an article (every per-article table but ``articles``), in the segment's own
    order, read from the file so a table added later is reached without a list here to forget."""
    from src.database.segment_schema import SEGMENT_TABLES

    out = []
    for t in SEGMENT_TABLES[1:]:
        cols = {str(r[1]) for r in con.execute(f'PRAGMA table_info("{t}")').fetchall()}
        if "article_id" in cols:
            out.append(t)
    return out


def _segment_shifts(con: Any, source_id: int) -> dict[int, list[int]]:
    """keyword id -> [mentions, articles] the source's NON-quarantined articles in this segment hold, as
    :func:`src.analytics.store.shift_keyword_counters_for_quarantine` reads them in the shared file."""
    out: dict[int, list[int]] = {}
    rows = con.execute(
        "SELECT km.keyword_id, SUM(km.count), COUNT(DISTINCT km.article_id) FROM keyword_mentions km"
        " JOIN articles a ON a.id = km.article_id WHERE a.source_id = ? AND a.quarantined IS NOT 1"
        " GROUP BY km.keyword_id",
        (source_id,),
    ).fetchall()
    for kid, men, arts in rows:
        d = out.setdefault(int(kid), [0, 0])
        d[0] += int(men or 0)
        d[1] += int(arts or 0)
    return out


def _delete_in_segment(seg: Segment, con: Any, source_id: int) -> int | None:
    """Delete the source's rows from one segment in ONE transaction, the file's generation raised inside it. Returns the
    new generation, or None when the segment held no row of the source (nothing is written then)."""
    from src.database.segment_open import require_writes
    from src.database.segments import segment_counters

    require_writes()
    if con.execute("SELECT 1 FROM articles WHERE source_id = ? LIMIT 1", (source_id,)).fetchone() is None and (
        con.execute("SELECT 1 FROM keyword_mentions WHERE source_id = ? LIMIT 1", (source_id,)).fetchone() is None
    ):
        return None
    con.execute("BEGIN IMMEDIATE")
    try:
        for fts_table in ("article_fts", "article_fts_title"):
            # FTS5's own secure delete: a deleted document's terms leave the index now, not at a later merge.
            con.execute(f"INSERT INTO {fts_table}({fts_table}, rank) VALUES ('secure-delete', 1)")  # nosec B608 - fixed names
        ids = "SELECT id FROM articles WHERE source_id = ?"
        for t in reversed(_child_tables(con)):
            extra = " OR source_id = ?" if t == "keyword_mentions" else ""
            params = (source_id, source_id) if extra else (source_id,)
            con.execute(f'DELETE FROM "{t}" WHERE article_id IN ({ids}){extra}', params)  # nosec B608 - names from the file
        con.execute("DELETE FROM articles WHERE source_id = ?", (source_id,))
        for fts_table in ("article_fts", "article_fts_title"):
            con.execute(f"INSERT INTO {fts_table}({fts_table}, rank) VALUES ('secure-delete', 0)")  # nosec B608 - fixed names
        con.execute("UPDATE segment_meta SET generation = generation + 1")
        counters = segment_counters(con)
        if counters is None:
            raise SegmentError("the segment records no generation")
        con.execute("COMMIT")
    except BaseException:
        if getattr(con, "in_transaction", False):
            con.execute("ROLLBACK")
        raise
    return counters[0]


# --- the intent -----------------------------------------------------------------------------------------------------------


def _shared_identity(session: Any) -> list[int] | None:
    """(device, inode) of the shared file the session is on, or None for an in-memory or unreadable one."""
    try:
        rows = session.connection().exec_driver_sql("PRAGMA database_list").fetchall()
        path = next((str(r[2]) for r in rows if str(r[1]) == "main"), "")
        if not path:
            return None
        st = os.stat(path)
    except Exception:  # noqa: BLE001 - no identity: no intent is acted on automatically
        return None
    return [int(st.st_dev), int(st.st_ino)]


def _source_binding(session: Any, source_id: int) -> list[Any] | None:
    from src.database.models import Source

    row = session.query(Source.id, Source.domain, Source.name).filter(Source.id == source_id).one_or_none()
    return None if row is None else [int(row[0]), str(row[1]), str(row[2])]


def _intent_key(source_id: int) -> str:
    return f"{INTENT_PREFIX}{int(source_id)}"


def read_intent(session: Any, source_id: int) -> dict | None:
    from src.database.models import DerivedMeta

    raw = session.query(DerivedMeta.value).filter(DerivedMeta.key == _intent_key(source_id)).scalar()
    if raw is None:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return {}
    return rec if isinstance(rec, dict) else {}


def _bound_here(session: Any, source_id: int, rec: dict) -> bool:
    """Whether a stored intent was written for THIS shared file and THIS source row."""
    return (
        rec.get("v") == _INTENT_VERSION
        and rec.get("file") is not None
        and rec.get("file") == _shared_identity(session)
        and rec.get("source") == _source_binding(session, source_id)
    )


def _write_intent(session: Any, source_id: int, shifts: dict[int, list[int]], segs: list[Segment]) -> None:
    from datetime import UTC, datetime

    from src.database.models import DerivedMeta

    rec = {
        "v": _INTENT_VERSION,
        "file": _shared_identity(session),
        "source": _source_binding(session, source_id),
        "segments": [s.seg_no for s in segs],
        "shifts": {str(k): v for k, v in sorted(shifts.items())},
    }
    session.merge(DerivedMeta(key=_intent_key(source_id), value=json.dumps(rec), updated_at=datetime.now(UTC)))


def _stored_shifts(rec: dict) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    for k, v in (rec.get("shifts") or {}).items():
        if isinstance(v, list) and len(v) == 2 and all(isinstance(n, int) and not isinstance(n, bool) for n in v):
            out[int(k)] = [int(v[0]), int(v[1])]
    return out


def deleting_source_ids(con: Any) -> frozenset[int]:
    """Every source with a delete in progress (an intent, bound here or not), read through a plain DBAPI connection to the
    shared file: what a segment write consults before it adds a row naming a source."""
    try:
        rows = con.execute(
            "SELECT key FROM derived_meta WHERE substr(key, 1, ?) = ?", (len(INTENT_PREFIX), INTENT_PREFIX)
        ).fetchall()
    except Exception:  # noqa: BLE001 - no derived_meta yet: nothing is being deleted
        return frozenset()
    out = set()
    for (k,) in rows:
        tail = str(k)[len(INTENT_PREFIX):]
        if tail.isdigit():
            out.add(int(tail))
    return frozenset(out)


def pending_deletions(session: Any) -> dict[int, Pending]:
    """source id -> :class:`Pending` for the sources list: a delete started and not finished. Reads the shared file only."""
    from src.database.models import DerivedMeta

    out: dict[int, Pending] = {}
    for key, raw in session.query(DerivedMeta.key, DerivedMeta.value).filter(DerivedMeta.key.startswith(INTENT_PREFIX, autoescape=True)):
        tail = str(key)[len(INTENT_PREFIX):]
        if not tail.isdigit():
            continue
        sid = int(tail)
        try:
            rec = json.loads(raw)
        except ValueError:
            rec = {}
        if not isinstance(rec, dict) or not _bound_here(session, sid, rec):
            out[sid] = Pending(sid, None, "other_copy")
            continue
        last = rec.get("unavailable")
        seg_no = last if isinstance(last, int) and not isinstance(last, bool) else None
        out[sid] = Pending(sid, seg_no, "unavailable" if seg_no is not None else "interrupted")
    return out


def _note_unavailable(session: Any, source_id: int, seg_no: int) -> None:
    """Record, in the intent, which segment stopped the delete (for the sources list). Best effort."""
    from src.database.models import DerivedMeta

    try:
        row = session.get(DerivedMeta, _intent_key(source_id))
        if row is None:
            return
        rec = json.loads(row.value)
        rec["unavailable"] = int(seg_no)
        row.value = json.dumps(rec)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - only the sources list's wording depends on it
        session.rollback()
        log_failure(_LOG, "a pending delete's note could not be written", exc, level=logging.DEBUG)


# --- the delete -----------------------------------------------------------------------------------------------------------


def delete_source_everywhere(session: Any, source_id: int, *, key: str | None = None, adopt: bool = False) -> bool:
    """Delete one source from the shared file and from every segment (the module text). Takes the write gate itself, the
    session's connection first, in two holds: steps 1-2, then steps 3-4 (a commit gives the connection back to the pool,
    and a second take UNDER the gate is the order ``writer.connection_first`` forbids). Between the two holds a shared-file
    ingest may add an article of the source, which step 4 deletes with the rest; a segment write may not
    (:func:`deleting_source_ids`).

    Returns False when no segment is registered and no delete is pending (the caller then runs the shared-file delete as
    it always did); True when the source is deleted everywhere. Raises :class:`SourceDeleteRefused` (nothing written
    anywhere) or :class:`SourceDeletePending` (the intent stays and the delete finishes later).

    ``adopt``: a person asked for this delete. An intent written in another copy of the corpus is then set aside and the
    delete starts over, every segment read afresh; without it (:func:`finish_pending`) such an intent is never acted on."""
    from src.database.writer import connection_first, write_lock

    connection_first(session)
    with write_lock():
        segs = segments_to_reach(session)
        rec = read_intent(session, source_id)
        if not segs and rec is None:
            return False
        if rec is not None and not _bound_here(session, source_id, rec):
            if not adopt:
                session.rollback()
                raise SourceDeletePending(None, "other_copy")
            rec = None  # a person deleted it again: start over, from what every segment holds now
        if rec is None:
            try:
                cons = _open_all(segs, key)
            except SegmentUnavailable as e:
                session.rollback()
                raise SourceDeleteRefused(e.seg_no, e.reason) from None
            reading = 0
            try:
                shifts: dict[int, list[int]] = {}
                for seg, con in cons:
                    reading = seg.seg_no
                    for kid, (men, arts) in _segment_shifts(con, source_id).items():
                        d = shifts.setdefault(kid, [0, 0])
                        d[0] += men
                        d[1] += arts
            except Exception as exc:  # noqa: BLE001 - nothing is written yet: a refusal, the text in the debug log
                session.rollback()
                log_failure(_LOG, "a corpus segment's rows could not be read for a delete", exc, level=logging.DEBUG)
                raise SourceDeleteRefused(reading, "unreadable") from None
            finally:
                _close_all(cons)
            try:
                _write_intent(session, source_id, shifts, segs)
                session.commit()  # step 2: from here the delete is finished, never refused
            except Exception:
                session.rollback()
                raise
    connection_first(session)
    with write_lock():
        rec = read_intent(session, source_id)
        if rec is None:
            return True  # another delete of the same source finished it between the two holds
        if not _bound_here(session, source_id, rec):
            session.rollback()
            raise SourceDeletePending(None, "other_copy")
        shifts = _stored_shifts(rec)
        try:
            cons = _open_all(segments_to_reach(session), key)
        except SegmentUnavailable as e:
            _note_unavailable(session, source_id, e.seg_no)
            raise SourceDeletePending(e.seg_no, e.reason) from None
        generations: list[tuple[int, int]] = []
        try:
            for seg, con in cons:
                try:
                    g = _delete_in_segment(seg, con, source_id)
                except Exception as exc:  # noqa: BLE001 - that segment rolled back: it still holds all the source's rows
                    log_failure(_LOG, "a corpus segment's rows could not be deleted", exc, level=logging.DEBUG)
                    _note_unavailable(session, source_id, seg.seg_no)
                    raise SourceDeletePending(seg.seg_no, "unreadable") from None
                if g is None:
                    continue  # the segment held no row of the source: nothing was written to it
                generations.append((seg.seg_no, g))
        finally:
            _close_all(cons)
        _finish_in_shared(session, source_id, shifts, generations)
    return True


def _finish_in_shared(session: Any, source_id: int, shifts: dict[int, list[int]], generations: list[tuple[int, int]]) -> None:
    """Step 4, one shared-file transaction: the counters (the shared articles as row 429 moves them, and the stored segment
    shifts), the registry's generations, the source, the intent; committed by the strict epoch bump."""
    from src.analytics.corpus_epoch import bump_corpus_epoch
    from src.analytics.store import remove_deleted_articles_from_keyword_counters
    from src.database.models import Article, DerivedMeta, Source

    try:
        article_ids = [a for (a,) in session.query(Article.id).filter(Article.source_id == source_id)]
        remove_deleted_articles_from_keyword_counters(session, article_ids)
        _shift_down(session, shifts)
        for seg_no, g in generations:
            session.connection().exec_driver_sql(
                "UPDATE corpus_segments SET generation = ? WHERE seg_no = ? AND (generation IS NULL OR generation < ?)",
                (g, seg_no, g),
            )
        source = session.get(Source, source_id)
        if source is not None:
            session.delete(source)
        row = session.get(DerivedMeta, _intent_key(source_id))
        if row is not None:
            session.delete(row)
    except Exception:
        session.rollback()
        raise
    bump_corpus_epoch(session, reason="delete_source", strict=True)


def _shift_down(session: Any, shifts: dict[int, list[int]]) -> None:
    """Take the stored segment shifts out of the keyword counters (the floor and the warning are the shared shift's)."""
    from src.database.models import Keyword

    kids = sorted(shifts)
    clamped = 0
    for i in range(0, len(kids), _CHUNK):
        for kw in session.query(Keyword).filter(Keyword.id.in_(kids[i : i + _CHUNK])).all():
            d_men, d_art = shifts[kw.id]
            men = (kw.mention_count or 0) - d_men
            art = (kw.article_count or 0) - d_art
            if men < 0 or art < 0:
                clamped += 1
            kw.mention_count = max(0, men)
            kw.article_count = max(0, art)
    if clamped:
        _LOG.warning("a segment delete floored %d keyword counter(s) at zero; reconcile will repair", clamped)


def finish_pending(session: Any, *, key: str | None = None) -> dict[str, int]:
    """Finish every pending delete bound to this copy of the corpus (the next writer start, before any ingest). One that
    cannot finish yet stays pending; one written in another copy is left for a person. Returns counts only."""
    done = still = left = 0
    for sid, p in sorted(pending_deletions(session).items()):
        if p.reason == "other_copy":
            left += 1
            continue
        try:
            delete_source_everywhere(session, sid, key=key)
            done += 1
        except SourceDeletePending:
            still += 1
    return {"finished": done, "pending": still, "other_copy": left}


# --- the keyword prune ----------------------------------------------------------------------------------------------------


class SegmentKeywordUse:
    """Which keywords any segment still uses (a mention, or an article's top keyword), for the orphan-keyword prune. Every
    segment is opened read-only once, at the first question (a keyed open pays a key derivation: once per pass, never once
    per chunk), and :meth:`close` closes them. A segment that cannot be read raises :class:`SourceDeleteRefused` naming it,
    so a prune never deletes a keyword a segment it could not read might use."""

    def __init__(self, session: Any, *, key: str | None = None) -> None:
        self._session = session
        self._key = key
        self._cons: list[tuple[Segment, Any]] | None = None

    def _open(self) -> list[tuple[Segment, Any]]:
        from src.database import segment_open

        if self._cons is not None:
            return self._cons
        cons: list[tuple[Segment, Any]] = []
        try:
            for seg in segments_to_reach(self._session):
                if seg.state not in ("open", "closed"):
                    raise SourceDeleteRefused(seg.seg_no, "in_use")  # a bulk load: its rows are not readable yet
                try:
                    cons.append((seg, segment_open.open_segment(seg, key=self._key)))
                except SegmentUnavailable as e:
                    raise SourceDeleteRefused(e.seg_no, e.reason) from None
        except BaseException:
            _close_all(cons)
            raise
        self._cons = cons
        return cons

    def used(self, keyword_ids: list[int]) -> set[int]:
        used: set[int] = set()
        if not keyword_ids:
            return used
        for seg, con in self._open():
            try:
                for i in range(0, len(keyword_ids), _CHUNK):
                    chunk = list(keyword_ids[i : i + _CHUNK])
                    marks = ",".join("?" * len(chunk))
                    for sql in (
                        f"SELECT DISTINCT keyword_id FROM keyword_mentions WHERE keyword_id IN ({marks})",  # nosec B608
                        f"SELECT DISTINCT top_keyword_id FROM articles WHERE top_keyword_id IN ({marks})",  # nosec B608
                    ):
                        used.update(int(k) for (k,) in con.execute(sql, chunk).fetchall())
            except Exception as exc:  # noqa: BLE001 - an unreadable segment refuses the prune; the text stays in the debug log
                log_failure(_LOG, "a corpus segment's keywords could not be read", exc, level=logging.DEBUG)
                raise SourceDeleteRefused(seg.seg_no, "unreadable") from None
        return used

    def close(self) -> None:
        if self._cons is not None:
            _close_all(self._cons)
            self._cons = None
