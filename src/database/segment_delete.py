"""Deletes that reach into every segment file (R826 stage 4b, docket row 409).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A source's articles may sit in the shared file AND in any segment, and no transaction spans two files (R826 §2). A source
delete therefore runs in four steps, all under the single-writer gate:

1. Every registered segment is opened for writing, with every check the opener makes. If ONE cannot be (missing, held,
   damaged, being loaded, the switch off), the delete is REFUSED with "segment N unavailable" and nothing is written
   anywhere: not the shared file, not any segment.
2. With every segment's write lock held (BEGIN IMMEDIATE, so no segment transaction is half-way through), the keyword-counter
   shifts the segment rows will cause are read from every segment, as the shared delete reads its own (non-quarantined
   articles only, row 429), and one INTENT is committed to the shared file: the source id, those shifts and the segments.
   The segment locks are then let go. From then on the source is being deleted: no segment write may add a row naming it
   (``segment_write.check_shared_references``, inside the writer's own transaction, which also holds the write gate).
3. Each segment deletes the source's rows in a transaction of its own (``secure_delete`` and the search indexes'
   ``secure-delete``, so the freed pages and the index keep none of the deleted text), raising its generation.
4. One shared-file transaction moves the counters by the shared articles (as before) and by the stored shifts, deletes the
   source, removes the intent and bumps the corpus epoch strictly.

A crash, or a segment that becomes unavailable, after step 2 leaves the intent: the delete is then PENDING, never refused and
never half-applied to one segment (each segment's step is one transaction, and repeating it deletes nothing more). It is
finished by the next delete of the same source, or by :func:`finish_pending`, which every collection pass calls before it
ingests (:func:`finish_pending_before_ingest`, R856 (4)). The counters stay exact because the shifts
were read before any row went and are applied only in step 4, in the same transaction that removes the intent: the shared
file's counters and its intent always travel together.

THE INTENT NEVER ACTS ON ITS OWN UNLESS IT IS PROVABLY THIS INSTALLATION'S OWN (R856). A shared file can be copied in with
an intent inside it, so evidence the shared file alone carries proves nothing; every one of these must hold, and any miss or
unreadable value means "not ours" (:func:`_ours`):

(a) the shared file's corpus identity (``segments.CORPUS_ID_KEY``, random, made with the first segment) equals the one the
    intent recorded AND the one every segment it names records (``segment_meta.corpus_id``): a shared file from another
    corpus fails here;
(b) the delete generation (``DELETE_GEN_KEY``) the shared file holds is not older than the intent's, nor than any segment's
    ``delete_generation`` (stamped inside each segment's own delete transaction): an OLDER copy of this corpus's shared file,
    put back in place, fails here once any delete finished after it was taken;
(c) the installation-side at-rest record (never carried by a backup, R828 (3)) holds the intent's random nonce, bound by an
    HMAC under the record's own key to this very file (``at_rest_state.pending_delete_names``); every replace of the corpus
    file drops those entries (``at_rest_state.forget``), so an intent arriving through a restore, an import or a swap never
    matches again, whatever else does (R856 (3));
(d) the shared file's (device, inode) is the one the intent recorded. Where a filesystem reports no inode (0, some FAT or
    network volumes) this is never taken as matching.

Otherwise nothing is finished automatically, and the source shows "deletion pending" until a person deletes it again. That
delete uses the stored shifts, which belong to the counters of the file they travelled with. (A merge restore never carries
``derived_meta``: ``backup.merge._MERGE_NOT_CARRIED``.)

The intent holds ids and counts only: no title, no text, no path.

WHAT SECURE DELETE DOES NOT REACH: in rollback-journal mode each deleted page is first copied to ``-journal``, which SQLite
unlinks after the commit without overwriting. On a plaintext corpus its blocks may keep the text until the disk reuses
them, as for the shared file; an encrypted corpus's journal holds ciphertext only.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.database.segment_open import FilesFrozen, SegmentUnavailable, _held_or_unreadable
from src.database.segments import Segment, SegmentError
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)

#: The ``derived_meta`` key of a pending source delete: this prefix and the source id.
INTENT_PREFIX = "segment_delete.source."
_INTENT_VERSION = 2
#: R856 (1b): the ``derived_meta`` key of the shared file's delete generation, raised by every intent.
DELETE_GEN_KEY = "segment_delete.generation"
#: R862 (1): the shared file's run token, matched against the at-rest record's (``at_rest_state.RUN_TOKEN_FIELD``).
RUN_TOKEN_KEY = "segment_delete.run_token"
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
    # "unavailable", "interrupted" (nothing is unavailable now; the next writer start finishes it), "other_copy", or "put_back"
    # (R862: this installation's own delete, in a file put back from an earlier run). The last two wait for a person.
    reason: str
    not_reached: int = 0  # how many segments the last attempt could not open (R856 (5): "N segments not reached")
    # R856 (2): the source's articles still in segments, as the intent recorded them when the delete started, less the
    # segments a later attempt finished. None when the intent records no readable count. An UPPER bound: an attempt that
    # stopped after finishing a segment it could not note (a failed step 4) leaves that segment counted.
    seg_remaining: int | None = None
    # A person dismissed the prompt for a delete that is not this copy's own: shown "partly deleted", finished only by their
    # delete. Reported only while the delete still reads as not this copy's own: one that proves bound here again (a segment
    # registered again, the record readable again) is this copy's own and finishes as R856 (1) allows (security read 1).
    dismissed: bool = False
    readable: bool = True  # False: the intent cannot be read at all (nothing to dismiss; a person's delete starts it over)


# --- the registry and the segments ----------------------------------------------------------------------------------------


class _SessionCon:
    """The session's own connection, read through the plain ``execute(sql, params).fetchall()`` the registry reads use."""

    def __init__(self, session: Any) -> None:
        self._c = session.connection()

    def execute(self, sql: str, params: tuple = ()) -> Any:
        return self._c.exec_driver_sql(sql, params)


def segments_to_reach(session: Any) -> list[Segment]:
    """The registered segment files a delete must reach: every row but segment 0, the abandoned ones (whose files were
    never complete and hold no row anyone reads) and the merged ones (their rows are in the part they were joined into)."""
    from src.database.segments import registry

    return [s for s in registry(_SessionCon(session)) if not s.implicit and s.seg_no >= 1 and s.state not in ("abandoned", "merged")]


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


#: Row 758. A keyword mention that names the source itself, whose article id is one of THIS segment's own ids, and that has
#: no article row here (never written by this project: the file's own foreign key forbids it; a file from another build
#: may hold one). An id of this segment's range is never given out by another file, so no article anywhere holds the row.
#: Bound: the source, the segment's first id, its last id twice (NULL: the range has no end).
_ARTICLELESS_MENTION_SQL = (
    "SELECT 1 FROM keyword_mentions AS km"
    " WHERE km.source_id = ? AND km.article_id >= ? AND (? IS NULL OR km.article_id <= ?)"
    " AND NOT EXISTS (SELECT 1 FROM articles AS a WHERE a.id = km.article_id) LIMIT 1"
)
#: The delete of exactly those rows (the same conditions, word for word).
_DELETE_ARTICLELESS_MENTIONS_SQL = (
    "DELETE FROM keyword_mentions AS km"
    " WHERE km.source_id = ? AND km.article_id >= ? AND (? IS NULL OR km.article_id <= ?)"
    " AND NOT EXISTS (SELECT 1 FROM articles AS a WHERE a.id = km.article_id)"
)
#: The mentions still naming the source after that delete and the by-article deletes: on an article of ANOTHER source, or
#: with an article id outside this segment's own ids. Counted for the log, never removed.
_KEPT_MENTIONS_SQL = "SELECT COUNT(*) FROM keyword_mentions WHERE source_id = ?"


def _delete_in_segment(seg: Segment, con: Any, source_id: int, g: int = 0) -> int | None:
    """Delete the source's rows from one segment in ONE transaction, the file's generation raised inside it, and the delete's
    generation ``g`` stamped (R856 (1b): never lowered; a segment holding no row of the source is not stamped). Returns the
    file's generation after it (unchanged, and nothing written, when the segment held no article of the source and no
    mention naming it without an article, row 758), or None when the file records none. Runs inside
    ``segment_open.write_section`` (R871: never under a backup's read)."""
    from src.database.segment_open import write_section

    with write_section():
        return _delete_rows_in_segment(seg, con, source_id, g)


def _delete_rows_in_segment(seg: Segment, con: Any, source_id: int, g: int) -> int | None:
    from src.database.segments import segment_counters

    if (
        con.execute("SELECT 1 FROM articles WHERE source_id = ? LIMIT 1", (source_id,)).fetchone() is None
        and con.execute(_ARTICLELESS_MENTION_SQL, (source_id, seg.id_lo, seg.id_hi, seg.id_hi)).fetchone() is None
    ):
        # Nothing to delete (or a rerun after this segment's delete committed): the file's generation is returned, so a
        # rerun still raises the registry to it (a lost step 4 must not leave the registry at the pre-delete number).
        counters = segment_counters(con)
        return None if counters is None else counters[0]
    con.execute("BEGIN IMMEDIATE")
    try:
        for fts_table in ("article_fts", "article_fts_title"):
            # FTS5's own secure delete: a deleted document's terms leave the index now, not at a later merge.
            con.execute(f"INSERT INTO {fts_table}({fts_table}, rank) VALUES ('secure-delete', 1)")  # nosec B608 # fixed names
        ids = "SELECT id FROM articles WHERE source_id = ?"
        # By ARTICLE only, as the shared file's cascade deletes: a mention's own source_id is a denormalised copy that a
        # moved article does not update, so it never decides what goes.
        for t in reversed(_child_tables(con)):
            con.execute(f'DELETE FROM "{t}" WHERE article_id IN ({ids})', (source_id,))  # nosec B608 # names from the file
        # Row 758: the mentions that name this source themselves and are still here (those of its own articles went by
        # article just above). One whose article is in this segment under another source is that article's row and stays.
        # One whose article id is outside this segment's own ids stays too (another file may hold that article). One with
        # an id of this segment's own and NO article row here belongs to no article of any source and names this one: it
        # goes. Run while this source's articles are still rows, so an article row of any kind keeps its mentions out of
        # the statement. What stays is counted for the log.
        removed = int(con.execute(
            _DELETE_ARTICLELESS_MENTIONS_SQL, (source_id, seg.id_lo, seg.id_hi, seg.id_hi)
        ).rowcount or 0)
        kept = int(con.execute(_KEPT_MENTIONS_SQL, (source_id,)).fetchone()[0] or 0)
        con.execute("DELETE FROM articles WHERE source_id = ?", (source_id,))
        for fts_table in ("article_fts", "article_fts_title"):
            con.execute(f"INSERT INTO {fts_table}({fts_table}, rank) VALUES ('secure-delete', 0)")  # nosec B608 # fixed names
        con.execute("UPDATE segment_meta SET generation = generation + 1")
        # Every segment file is made with the column (``segments._SEGMENT_META_DDL``); a failure rolls this segment back and the
        # delete stays pending, never a segment that silently lacks its stamp (security read 1).
        con.execute("UPDATE segment_meta SET delete_generation = ? WHERE delete_generation < ?", (int(g), int(g)))
        counters = segment_counters(con)
        if counters is None:
            raise SegmentError("the segment records no generation")
        con.execute("COMMIT")
    except BaseException:
        if getattr(con, "in_transaction", False):
            con.execute("ROLLBACK")
        raise
    if kept or removed:  # after the commit, so the line is never about rows a rollback put back; numbers only
        _LOG.warning(
            "source delete, segment %d: %d keyword mention(s) naming the source with no article were removed; "
            "%d naming it on another source's article or outside the segment's ids were kept", seg.seg_no, removed, kept,
        )
    return counters[0]


# --- the intent -----------------------------------------------------------------------------------------------------------


def _shared_path(session: Any) -> Path | None:
    """The shared file the session is on, or None for an in-memory or unreadable one."""
    try:
        rows = session.connection().exec_driver_sql("PRAGMA database_list").fetchall()
        path = next((str(r[2]) for r in rows if str(r[1]) == "main"), "")
    except Exception:  # noqa: BLE001
        return None
    return Path(path) if path else None


def _shared_identity(session: Any) -> list[int] | None:
    """(device, inode) of the shared file the session is on, or None for an in-memory or unreadable one."""
    try:
        path = _shared_path(session)
        if path is None:
            return None
        st = os.stat(path)
    except Exception:  # noqa: BLE001 - no identity: no intent is acted on automatically
        return None
    if not st.st_ino:
        return None  # no inode on this filesystem: nothing is ever taken as the same file
    return [int(st.st_dev), int(st.st_ino)]


def _intent_key(source_id: int) -> str:
    return f"{INTENT_PREFIX}{int(source_id)}"


def read_intent(session: Any, source_id: int) -> dict | None:
    from src.database.models import DerivedMeta

    raw = session.query(DerivedMeta.value).filter(DerivedMeta.key == _intent_key(source_id)).scalar()
    if raw is None:
        return None
    try:
        rec = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return rec if isinstance(rec, dict) else {}


def _shared_meta(session: Any, key: str) -> str | None:
    from src.database.models import DerivedMeta

    try:
        v = session.query(DerivedMeta.value).filter(DerivedMeta.key == key).scalar()
    except Exception:  # noqa: BLE001
        return None
    return None if v is None else str(v)


def _shared_generation(session: Any) -> int | None:
    """The shared file's delete generation: 0 when none was ever written, None when the value is damaged."""
    raw = _shared_meta(session, DELETE_GEN_KEY)
    if raw is None:
        return 0
    return _int(int(raw)) if _is_id(raw) else None


#: The largest delete generation taken as one (far below SQLite's 2**63 - 1, so a stamp can never overflow).
_GEN_MAX = 2**53


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= _GEN_MAX else None


def _bound_here(session: Any, source_id: int, rec: dict, *, run: bool = True) -> bool:
    """R856 (1): the evidence the shared file and the installation's record give, without opening a segment: the intent is
    this version and names this source, (a) its corpus identity is the shared file's, (b) the shared generation is not older
    than the intent's, (c) the record holds its nonce bound to this file, (d) it names this file's (device, inode), and (e,
    R862) the file holds this run's token. The segments' half of (a) and (b) is :func:`_ours`."""
    from src.database import at_rest_state
    from src.database.segments import CORPUS_ID_KEY, is_corpus_id

    if not (rec.get("v") == _INTENT_VERSION and rec.get("source") == int(source_id)):
        return False
    if rec.get("file") is None or rec.get("file") != _shared_identity(session):  # (d)
        return False
    cid = rec.get("corpus")
    if not is_corpus_id(cid) or _shared_meta(session, CORPUS_ID_KEY) != cid:  # (a), the shared half
        return False
    g, shared_g = _int(rec.get("g")), _shared_generation(session)
    if g is None or shared_g is None or g < 1 or shared_g < g:  # (b), the shared half
        return False
    path = _shared_path(session)
    if path is None or not at_rest_state.pending_delete_names(path, rec.get("nonce")):  # (c)
        return False
    return _this_run(session, path) if run else True  # (e); ``run=False`` only to word a put-back file (:func:`_put_back`)


def _this_run(session: Any, path: Path) -> bool:
    """R862 (1), check (e): the shared file holds the run token the at-rest record holds. A copy of the file taken in an
    earlier run and put back in place (even over the same inode, where (d) cannot tell) carries a token the record has since
    replaced. A copy taken and put back within one run is accepted: nothing on disk tells the two apart (R862 (1))."""
    from src.database import at_rest_state

    return at_rest_state.run_token_matches(path, _shared_meta(session, RUN_TOKEN_KEY))


def _put_back(session: Any, source_id: int, rec: dict) -> bool:
    """Whether the ONLY failed check is the run token (e): the delete is this installation's own, in this very file, and the
    file was put back from an earlier run. Never raises."""
    try:
        path = _shared_path(session)
        if path is None or _this_run(session, path):
            return False
        return _bound_here(session, source_id, rec, run=False)
    except Exception:  # noqa: BLE001
        return False


def _named_segments(rec: dict) -> set[int] | None:
    named = rec.get("segments")
    if not isinstance(named, list) or not named or not all(_int(n) is not None for n in named):
        return None  # an intent names at least one segment (none: it would never have been written)
    return set(named)


def _ours(session: Any, source_id: int, rec: dict, cons: list[tuple[Segment, Any]]) -> bool:
    """R856 (1): all four, the segments' half included. Every segment the intent names is open in ``cons``, and EVERY segment
    the finish would touch (a segment registered since included) records the intent's corpus identity and a delete
    generation no newer than the shared file's. Anything unreadable is False; never raises."""
    from src.database.segments import segment_delete_evidence

    try:
        if not _bound_here(session, source_id, rec):
            return False
        named = _named_segments(rec)
        if named is None or not named <= {seg.seg_no for seg, _c in cons}:
            return False  # a segment the intent names is no longer registered: nothing about it can be checked
        shared_g = _shared_generation(session)
        if shared_g is None:
            return False
        for _seg, con in cons:
            ev = segment_delete_evidence(con)
            if ev is None or ev[0] != rec.get("corpus") or _int(ev[1]) is None or ev[1] > shared_g:  # above _GEN_MAX: damaged
                return False
        return True
    except Exception as exc:  # noqa: BLE001 - no evidence (security read 2): the delete waits for a person
        log_failure(_LOG, "a pending delete's evidence could not be read", exc, level=logging.DEBUG)
        return False


def _write_intent(
    session: Any, source_id: int, shifts: dict[int, list[int]], segs: list[Segment], seg_top: int = 0,
    counts: dict[int, int] | None = None,
) -> None:
    """The intent, in the caller's shared-file transaction, with what R856 (1) checks: a fresh nonce noted in the
    installation's record first, the delete generation raised, and the corpus identity."""
    import secrets
    from datetime import UTC, datetime

    from src.database import at_rest_state
    from src.database.models import DerivedMeta
    from src.database.segments import CORPUS_ID_KEY

    now = datetime.now(UTC)
    # Above the shared value AND every segment's stamp (``seg_top``), so a damaged or older shared value is overtaken rather
    # than leaving later deletes below a segment's stamp (security read 2).
    # Clamped below _GEN_MAX, so g is always one a later check reads (_int); at 2**53 deletes this is never reached in practice.
    g = min(max(_shared_generation(session) or 0, seg_top), _GEN_MAX - 1) + 1
    session.merge(DerivedMeta(key=DELETE_GEN_KEY, value=str(g), updated_at=now))
    nonce = secrets.token_hex(16)
    path = _shared_path(session)
    if path is not None:
        at_rest_state.note_pending_delete(path, nonce)  # False: only a person can finish it, which fails closed
        if _shared_meta(session, RUN_TOKEN_KEY) is None:
            # The run that made the corpus's first segment had no token at its start (security read 2 of part 2a): the
            # first intent gives the file one in ITS OWN transaction, so the two are on disk together or not at all. The
            # record keeps it as ``next`` (a match) until the next refresh. Refused (None) when the record already holds a
            # token: a file without one beside a record with one is a put-back file, and stays one.
            first = at_rest_state.begin_run_token(path, None)
            if first is not None:
                session.merge(DerivedMeta(key=RUN_TOKEN_KEY, value=first, updated_at=now))
    rec = {
        "v": _INTENT_VERSION,
        "file": _shared_identity(session),
        "source": int(source_id),
        "segments": [s.seg_no for s in segs],
        "shifts": {str(k): v for k, v in sorted(shifts.items())},
        "nonce": nonce,
        "g": g,
        "corpus": _shared_meta(session, CORPUS_ID_KEY),
        # The source's article count per segment holding any, for the sources list (R856 (2)); never checked, never acted on.
        "counts": {str(k): int(v) for k, v in sorted((counts or {}).items())},
    }
    session.merge(DerivedMeta(key=_intent_key(source_id), value=json.dumps(rec), updated_at=now))


def _stored_shifts(rec: dict) -> dict[int, list[int]] | None:
    """The shifts an intent stored, or None when the record cannot be read as one (corrupt, or another version)."""
    if rec.get("v") != _INTENT_VERSION or not isinstance(rec.get("shifts"), dict):
        return None
    out: dict[int, list[int]] = {}
    for k, v in rec["shifts"].items():
        if not (_is_id(k) and isinstance(v, list) and len(v) == 2
                and all(isinstance(n, int) and not isinstance(n, bool) and n >= 0 for n in v)):
            return None
        out[int(k)] = [int(v[0]), int(v[1])]
    return out


def _is_id(text: Any) -> bool:
    """A plain ASCII decimal id in its canonical spelling (``str.isdigit`` alone accepts "²", which ``int`` refuses; "05" would
    name source 5 under a key no delete of source 5 ever writes or clears)."""
    return (isinstance(text, str) and text.isascii() and text.isdigit() and len(text) <= 18
            and (text == "0" or not text.startswith("0")))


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
        if _is_id(tail):
            out.add(int(tail))
    return frozenset(out)


def pending_deletions(session: Any) -> dict[int, Pending]:
    """source id -> :class:`Pending` for the sources list: a delete started and not finished. Reads the shared file only."""
    from src.database.models import DerivedMeta

    out: dict[int, Pending] = {}
    for key, raw in session.query(DerivedMeta.key, DerivedMeta.value).filter(DerivedMeta.key.startswith(INTENT_PREFIX, autoescape=True)):
        tail = str(key)[len(INTENT_PREFIX):]
        if not _is_id(tail):
            continue
        sid = int(tail)
        try:
            rec = json.loads(raw)
        except (TypeError, ValueError, RecursionError):
            rec = None  # unreadable: listed, never dismissable (a person's delete starts it over)
        if not isinstance(rec, dict):
            out[sid] = Pending(sid, None, "other_copy", readable=False)
            continue
        left = _segment_remaining(rec)
        dismissed = rec.get("dismissed") is True
        if not _bound_here(session, sid, rec) or not _still_registered(session, rec):
            put_back = _still_registered(session, rec) and _put_back(session, sid, rec)
            out[sid] = Pending(sid, None, "put_back" if put_back else "other_copy", 0, left, dismissed)
            continue
        last = rec.get("unavailable")
        seg_no = last if isinstance(last, int) and not isinstance(last, bool) else None
        missed = _int(rec.get("not_reached")) or (1 if seg_no is not None else 0)
        out[sid] = Pending(sid, seg_no, "unavailable" if seg_no is not None else "interrupted", missed, left)
    return out


def _segment_remaining(rec: dict) -> int | None:
    """The source's articles the intent recorded per segment, less the segments noted finished; None when unreadable."""
    counts = rec.get("counts")
    done = rec.get("done", [])
    if not isinstance(counts, dict) or not isinstance(done, list):
        return None
    finished = {d for d in done if _int(d) is not None}
    total = 0
    for k, v in counts.items():
        if not _is_id(k) or _int(v) is None:  # bounded (_GEN_MAX): an absurd stored number never reaches the list's JSON
            return None
        if int(k) not in finished:
            total += v
    return min(total, _GEN_MAX)


def _still_registered(session: Any, rec: dict) -> bool:
    """Whether every segment the intent names is still one a delete reaches (else nothing about it can be checked, and only a
    person finishes it: the sources list must not say it finishes by itself). Never raises."""
    try:
        named = _named_segments(rec)
        return named is not None and named <= {s.seg_no for s in segments_to_reach(session)}
    except Exception:  # noqa: BLE001
        return False


def _note_unavailable(
    session: Any, source_id: int, seg_no: int, missed: int = 1, done: Iterable[int] = ()
) -> None:
    """Record, in the intent, which segment stopped the delete, how many could not be reached, and which segments this
    attempt finished (for the sources list's remaining count). Best effort."""
    from src.database.models import DerivedMeta

    try:
        row = session.get(DerivedMeta, _intent_key(source_id))
        if row is None:
            return
        rec = json.loads(row.value)
        rec["unavailable"] = int(seg_no)
        rec["not_reached"] = max(1, int(missed))
        prior = rec.get("done") if isinstance(rec.get("done"), list) else []
        rec["done"] = sorted({int(d) for d in prior if isinstance(d, int) and not isinstance(d, bool)} | {int(d) for d in done})
        row.value = json.dumps(rec)
        session.commit()
    except Exception as exc:  # noqa: BLE001 - only the sources list's wording depends on it
        session.rollback()
        log_failure(_LOG, "a pending delete's note could not be written", exc, level=logging.DEBUG)


# --- the delete -----------------------------------------------------------------------------------------------------------


def open_intents(session: Any) -> list[dict[str, Any]]:
    """R871 (stage 7, R856 (3)): every open source-delete intent, read-only, for a backup to record as pending: the source,
    whether the intent could be read, whether a person dismissed it, and the per-segment counts it recorded (None when not
    readable). Writes nothing."""
    out = []
    for sid, p in sorted(pending_deletions(session).items()):
        rec = read_intent(session, sid) if p.readable else None
        counts = rec.get("counts") if isinstance(rec, dict) else None
        out.append({"source_id": sid, "readable": bool(p.readable), "dismissed": bool(p.dismissed),
                    "counts": dict(counts) if isinstance(counts, dict) else None})
    return out


def delete_source_everywhere(
    session: Any, source_id: int, *, key: str | None = None, adopt: bool = False, shared_only: Any = None,
    finish_only: bool = False,
) -> bool:
    """Delete one source from the shared file and from every segment (the module text). Takes the write gate itself, the
    session's connection first, in two holds: steps 1-2, then steps 3-4 (a commit gives the connection back to the pool,
    and a second take UNDER the gate is the order ``writer.connection_first`` forbids). Between the two holds a shared-file
    ingest may add an article of the source, which step 4 deletes with the rest; a segment write may not
    (:func:`deleting_source_ids`).

    ``shared_only``: the shared-file delete to run when no segment is registered and no delete is pending, called inside
    the SAME hold as that decision (a first segment registered between a decision and a later hold would be missed). Its
    result is returned. Without it, that case returns False and nothing is done.

    Returns True when the source is deleted everywhere. Raises :class:`SourceDeleteRefused` (nothing written anywhere) or
    :class:`SourceDeletePending` (the intent stays and the delete finishes later).

    ``adopt``: a person asked for this delete. An intent written for another copy of the file (or before one of the app's
    own whole-file swaps) is then finished with its stored shifts, which belong to the counters it travelled with; without
    it (:func:`finish_pending`) such an intent is never acted on.

    ``finish_only`` (:func:`finish_pending`, which nobody's click starts): only an intent read under this hold is finished.
    One that is gone (a person's delete finished it after the list was read; the id may even belong to a NEW source by
    now) returns False with nothing done, and one whose shifts do not read is left for a person's delete to start over
    (pending), never a fresh delete started unattended."""
    from src.database.writer import connection_first, write_lock

    connection_first(session)
    with write_lock():
        segs = segments_to_reach(session)
        rec = read_intent(session, source_id)
        if not segs and rec is None:
            return bool(shared_only()) if shared_only is not None else False
        if rec is not None and not _bound_here(session, source_id, rec) and not adopt:
            session.rollback()
            raise SourceDeletePending(None, "other_copy")
        if finish_only and (rec is None or _stored_shifts(rec) is None):
            session.rollback()
            if rec is None:
                return False
            raise SourceDeletePending(None, "unreadable")
        if rec is not None and _stored_shifts(rec) is None:
            # An intent that cannot be read as one (corrupt, another version): a person's delete starts it over. The
            # counters may then keep what segments already lost; the counter reconcile repairs them (reconcile_keyword_counters).
            rec = None
        if rec is None:
            _start(session, source_id, segs, key)
    connection_first(session)
    with write_lock():
        rec = read_intent(session, source_id)
        if rec is None:
            return True  # another delete of the same source finished it between the two holds
        shifts = _stored_shifts(rec)
        if shifts is None or (not _bound_here(session, source_id, rec) and not adopt):
            session.rollback()
            raise SourceDeletePending(None, "other_copy")
        cons, missed = _open_reachable(segments_to_reach(session), key)
        if missed:
            _close_all(cons)
            _note_unavailable(session, source_id, missed[0][0], len(missed))
            raise SourceDeletePending(missed[0][0], missed[0][1])
        if not adopt and not _ours(session, source_id, rec, cons):
            _close_all(cons)
            session.rollback()
            raise SourceDeletePending(None, "other_copy")
        generations: list[tuple[int, int]] = []
        finished: list[int] = []
        # The stamp is the intent's generation, never above the shared file's (an adopted intent from another copy may carry
        # any number: stamping it would put every segment above the shared value and stop each later automatic finish).
        g_rec = min(_int(rec.get("g")) or 0, _shared_generation(session) or 0)
        try:
            for seg, con in cons:
                try:
                    g = _delete_in_segment(seg, con, source_id, g_rec)
                except Exception as exc:  # noqa: BLE001 - that segment rolled back: it still holds all the source's rows
                    log_failure(_LOG, "a corpus segment's rows could not be deleted", exc, level=logging.DEBUG)
                    _note_unavailable(session, source_id, seg.seg_no, done=finished)
                    # Row 579: a backup holding the files is a passing reason, never the file's own failure.
                    reason = "files_busy" if isinstance(exc, FilesFrozen) else "unreadable"
                    raise SourceDeletePending(seg.seg_no, reason) from None
                finished.append(seg.seg_no)
                if g is None:
                    continue  # the file records no generation: the registry has nothing to catch up to
                generations.append((seg.seg_no, g))
        finally:
            _close_all(cons)
        _finish_in_shared(session, source_id, shifts, generations)
    path = _shared_path(session)
    if path is not None and isinstance(rec.get("nonce"), str):
        from src.database import at_rest_state

        at_rest_state.drop_pending_delete(path, rec["nonce"])
    return True


def _open_reachable(segs: list[Segment], key: str | None) -> tuple[list[tuple[Segment, Any]], list[tuple[int, str]]]:
    """Every segment opened for the finish, and the (number, reason) of each one that could not be: all are tried, so the
    sources list can say how many were not reached (R856 (5))."""
    cons: list[tuple[Segment, Any]] = []
    missed: list[tuple[int, str]] = []
    try:
        for seg in segs:
            try:
                cons.append((seg, _open_for_delete(seg, key)))
            except SegmentUnavailable as e:
                missed.append((e.seg_no, e.reason))
    except BaseException:
        _close_all(cons)
        raise
    return cons, missed


def _start(session: Any, source_id: int, segs: list[Segment], key: str | None) -> None:
    """Steps 1-2 under the caller's hold of the gate: every segment opened and LOCKED (BEGIN IMMEDIATE: a segment
    transaction already under way finishes first, and none starts until the intent is committed), the shifts read, the
    intent committed, the segment locks let go. Raises :class:`SourceDeleteRefused` with nothing written anywhere."""
    from src.database.segments import segment_delete_evidence

    try:
        cons = _open_all(segs, key)
    except SegmentUnavailable as e:
        session.rollback()
        raise SourceDeleteRefused(e.seg_no, e.reason) from None
    reading = 0
    try:
        shifts: dict[int, list[int]] = {}
        counts: dict[int, int] = {}
        seg_top = 0
        for seg, con in cons:
            reading = seg.seg_no
            con.execute("BEGIN IMMEDIATE")
            # Under the lock, so the number is the one the delete removes (no segment write adds a row of a source with an
            # intent, :func:`deleting_source_ids`): what the sources list says remains (R856 (2)).
            n = int(con.execute("SELECT COUNT(*) FROM articles WHERE source_id = ?", (source_id,)).fetchone()[0] or 0)
            if n:
                counts[seg.seg_no] = n
            for kid, (men, arts) in _segment_shifts(con, source_id).items():
                d = shifts.setdefault(kid, [0, 0])
                d[0] += men
                d[1] += arts
            ev = segment_delete_evidence(con)
            if ev is None:
                continue
            seg_top = max(seg_top, min(ev[1], _GEN_MAX - 1))
        reading = 0
        _write_intent(session, source_id, shifts, segs, seg_top, counts)
        session.commit()  # step 2: from here the delete is finished, never refused
        # R856 (4): from the intent on, the source's articles leave every aggregate (quarantine_scope), so the persisted
        # rollups rebuild without them. Best-effort, like every bump: a missed one only lags the rollup by one mutation.
        from src.analytics.corpus_epoch import bump_corpus_epoch

        bump_corpus_epoch(session, reason="delete_source_started")
    except SourceDeleteRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - nothing is written yet: a refusal, the text in the debug log
        session.rollback()
        if not reading:
            raise
        log_failure(_LOG, "a corpus segment's rows could not be read for a delete", exc, level=logging.DEBUG)
        raise SourceDeleteRefused(reading, _held_or_unreadable(exc)) from None
    finally:
        for _seg, con in cons:
            if getattr(con, "in_transaction", False):
                with contextlib.suppress(Exception):
                    con.execute("ROLLBACK")  # the lock only: nothing was written in it
        _close_all(cons)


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
    """Finish every pending delete bound to this copy of the corpus. The collection pass calls it before it ingests
    (:func:`finish_pending_before_ingest`, R856 (4)), and a person's delete finishes a pending one. One that cannot finish
    yet stays pending; one written for another copy is left for a person. Returns counts only."""
    done = still = left = put_back = dismissed = 0
    _drop_orphan_notes(session)
    for sid, p in sorted(pending_deletions(session).items()):
        if p.dismissed:  # only ever set on a delete that reads as not this copy's own (:class:`Pending`)
            dismissed += 1  # a person set it aside: only their delete finishes it (R856 (2))
            continue
        if p.reason == "put_back":
            put_back += 1
            continue
        if p.reason == "other_copy":
            left += 1
            continue
        try:
            if delete_source_everywhere(session, sid, key=key, finish_only=True):
                done += 1
        except SourceDeletePending:
            still += 1
        except Exception as exc:  # noqa: BLE001 - one source's failure never stops the others (security read 2, #2551)
            with contextlib.suppress(Exception):
                session.rollback()
            # the class only: a driver error's text can carry its parameters, here a source id (counts only, R856 (4))
            _LOG.warning("a pending source delete could not be finished this time (%s); it stays pending", type(exc).__name__)
            still += 1
    return {"finished": done, "pending": still, "other_copy": left, "put_back": put_back, "dismissed": dismissed}


def finish_pending_before_ingest(session: Any) -> dict[str, int] | None:
    """R856 (4): before an ingest pass, finish the pending deletes this copy may finish by itself, and log what happened
    with counts only (never a source name, id or address). ``None``, with nothing done and nothing logged, when the shared
    file holds no delete intent, which is every corpus without segment files: one indexed read. Never raises: a failure
    is logged and the pass goes on, since every pending delete stays pending and keeps its articles out of search and the
    figures until a later pass or a person finishes it."""
    try:
        if not _has_intents(session):
            return None
        counts = finish_pending(session)
    except Exception as exc:  # noqa: BLE001 - the pass goes on; the deletes stay pending (the docstring)
        with contextlib.suppress(Exception):  # the rollback of a failed read; the failure itself is logged below
            session.rollback()
        # the class only: a driver error's text can carry its parameters, here a source id (counts only)
        _LOG.warning("pending source deletes were not finished before this ingest pass (%s)", type(exc).__name__)
        return None
    # INFO when this pass finished a delete or one is still pending; a pass that only met deletes waiting on a person
    # (another copy's, put back, dismissed) logs at DEBUG, so the same line is not repeated at INFO on every pass.
    level = logging.INFO if counts["finished"] or counts["pending"] else logging.DEBUG
    _LOG.log(
        level,
        "pending source deletes before ingest: %d finished, %d still pending, %d another copy's, %d put back, %d dismissed",
        counts["finished"], counts["pending"], counts["other_copy"], counts["put_back"], counts["dismissed"],
    )
    return counts


def dismiss_pending(session: Any, source_id: int) -> bool:
    """A person dismisses the prompt for a delete that is not this copy's own (R856 (2)). The intent stays: the source is
    shown "partly deleted" with what remains, its articles stay out of search and every aggregate (the stored shifts still
    belong to the counters), nothing is deleted and nothing is restored, and only the person's own delete finishes it.
    Refused (False) for a delete this copy finishes by itself, and for a source with no intent."""
    from src.database.models import DerivedMeta
    from src.database.writer import connection_first, write_lock

    connection_first(session)
    with write_lock():
        p = pending_deletions(session).get(int(source_id))
        if p is None or p.reason not in ("other_copy", "put_back"):
            session.rollback()
            return False
        row = session.get(DerivedMeta, _intent_key(source_id))
        try:
            rec = json.loads(row.value) if row is not None else None
        except (TypeError, ValueError, RecursionError):
            rec = None
        if not isinstance(rec, dict):
            session.rollback()
            return False  # an unreadable intent is left exactly as it is; a person's delete starts it over
        rec["dismissed"] = True
        row.value = json.dumps(rec)
        session.commit()
    return True


def _has_intents(session: Any) -> bool:
    """Whether the shared file holds any delete intent, readable or not (an unreadable one still counts). Raises on a read
    failure, which the caller takes as "refresh nothing"."""
    from src.database.models import DerivedMeta

    return session.query(DerivedMeta.key).filter(DerivedMeta.key.startswith(INTENT_PREFIX, autoescape=True)).first() is not None


#: How long a refresh waits for the write gate (and SQLite for its lock) before it gives up: a refresh is never worth a stalled
#: start or a shutdown that a service manager kills before the write-back (security read of part 2a).
REFRESH_WAIT_S = 2.0


def _token_on_disk(session: Any) -> bool:
    """Whether the shared file's last commit is in the database file itself: not in WAL mode (a rollback-journal commit is),
    or a passive checkpoint (which waits for nobody) copied the whole log. Anything unreadable is False. Never raises."""
    try:
        con = session.connection()
        mode = str(con.exec_driver_sql("PRAGMA journal_mode").scalar() or "").lower()
        if mode != "wal":
            session.rollback()
            return True
        busy, log, done = con.exec_driver_sql("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        session.rollback()
        return busy == 0 and log >= 0 and done == log
    except Exception:  # noqa: BLE001
        with contextlib.suppress(Exception):
            session.rollback()
        return False


def refresh_run_token(session: Any, *, wait: float = REFRESH_WAIT_S) -> bool:
    """R862 (1): give the shared file and the at-rest record a new run token, together. Called at each clean close and at each
    start (the start-up upkeep), so a copy of the shared file from an earlier run, put back in place, no longer matches (check
    (e) of :func:`_bound_here`). Only on a corpus that has a corpus identity (segments were made): a corpus without segment
    files has no intent to protect, and gets no write at all. Refused, writing nothing, when the two tokens no longer match
    and the file holds an open delete: refreshing then would make a put-back file's delete look current. With no open delete
    the two are set in step again, so one put-back file does not send every later delete to a click.

    Order: the record notes the new token as ``next``, the file commits it, and the record makes it current once the file's
    commit is on disk (:func:`_token_on_disk`; otherwise the record keeps both until the next refresh). A crash or a power
    loss between leaves both matching. Waits at most ``wait`` seconds for the write gate (a busy gate is "not refreshed").
    NOT bounded by ``wait``: the pool checkout before it (the pool's own timeout), and SQLite's busy wait for ANOTHER process
    holding the file's write lock (no writer of this process can, under the gate). Returns whether a new token was written.
    Never raises."""
    from src.database import at_rest_state
    from src.database.models import DerivedMeta
    from src.database.segments import CORPUS_ID_KEY, is_corpus_id
    from src.database.writer import connection_first, write_lock

    try:
        path = _shared_path(session)
        if path is None:
            return False
        connection_first(session)
        with write_lock(timeout=wait):
            if not is_corpus_id(_shared_meta(session, CORPUS_ID_KEY)):
                session.rollback()
                return False
            current = _shared_meta(session, RUN_TOKEN_KEY)
            new = at_rest_state.begin_run_token(path, current, resync=not _has_intents(session))
            if new is None:
                session.rollback()
                return False
            from datetime import UTC, datetime

            session.merge(DerivedMeta(key=RUN_TOKEN_KEY, value=new, updated_at=datetime.now(UTC)))
            session.commit()
        # The record drops the old token only once the file's new one is ON DISK: under WAL with synchronous=NORMAL a commit
        # is in the log until a checkpoint, and a power loss before it would leave the file with the old token and the
        # record without it, for ever, with an open delete (security read 2). Until then the record keeps both, which match.
        if not _token_on_disk(session):
            return True
        return at_rest_state.commit_run_token(path, new)
    except Exception as exc:  # noqa: BLE001 - a missed refresh (WriteGateBusy included) only lengthens the run a put-back copy is accepted within
        with contextlib.suppress(Exception):
            session.rollback()
        log_failure(_LOG, "the run token could not be refreshed", exc, level=logging.DEBUG)
        return False


def _drop_orphan_notes(session: Any) -> None:
    """Remove the record's entries whose intent is gone (an intent whose commit failed after its note). Best effort."""
    from src.database import at_rest_state
    from src.database.models import DerivedMeta
    from src.database.writer import connection_first, write_lock

    path = _shared_path(session)
    if path is None or not at_rest_state.pending_delete_nonces(path):
        return
    # Under the write gate, which every intent's note-then-commit holds: a nonce noted for an intent not committed yet is
    # never taken for an orphan (security reads 1 and 2).
    connection_first(session)
    with write_lock():
        held = at_rest_state.pending_delete_nonces(path)
        live = set()
        for (raw,) in session.query(DerivedMeta.value).filter(DerivedMeta.key.startswith(INTENT_PREFIX, autoescape=True)):
            try:
                rec = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                continue
            if not isinstance(rec, dict) or not isinstance(rec.get("nonce"), str):
                continue
            live.add(rec["nonce"])
        session.rollback()
        at_rest_state.drop_pending_delete(path, held - live)


# --- the empty-source delete (row 409 writes-on condition (5)) -----------------------------------------------------------

#: What :func:`delete_sources_if_empty` found for a source. Only "deleted" deleted anything.
EMPTY_SOURCE_RESULTS = ("deleted", "empty", "has_articles", "unknown", "gone")


#: How long :func:`delete_sources_if_empty` waits for the shared file's write lock (another process's commit) before it
#: gives up, every source "unknown" and nothing written: it holds the write gate and every segment's lock meanwhile, so it
#: does not wait the connection's own 30 s.
SHARED_LOCK_WAIT_MS = 3000


def _hold_shared_write_lock(session: Any, source_id: int) -> None:
    """Take the shared file's write lock in the session's own transaction: a write that changes nothing (``enabled`` is
    named by no trigger; SQLite takes the lock even when no row matches). From here until the commit or rollback no other
    connection, in this process or another, can commit to the shared file, and every read the session makes sees the file
    as it is. The wait for the lock is bounded by :data:`SHARED_LOCK_WAIT_MS` for this statement only (the connection's
    own busy timeout is put back after it, as ``repair.py``'s fold does); a timeout raises, which the caller takes as
    "unknown"."""
    con = session.connection()
    previous = con.exec_driver_sql("PRAGMA busy_timeout").scalar()
    try:
        con.exec_driver_sql(f"PRAGMA busy_timeout={int(SHARED_LOCK_WAIT_MS)}")
        con.exec_driver_sql("UPDATE sources SET enabled = enabled WHERE id = ?", (int(source_id),))
    finally:
        with contextlib.suppress(Exception):
            con.exec_driver_sql(f"PRAGMA busy_timeout={int(previous) if previous is not None else 30000}")


def _release_segment_lock(con: Any) -> None:
    """Roll back the lock :func:`delete_sources_if_empty` took on one segment (the lock only: nothing was written in it).
    Never raises (row 742): reading ``in_transaction`` on a connection that is already closed raises, and one such
    connection must not skip the rollback and the close of the others. A closed connection holds no lock."""
    try:
        if not con.in_transaction:
            return
        con.execute("ROLLBACK")
    except Exception as exc:  # noqa: BLE001 - the close that follows drops the lock too; the text stays in the debug log
        log_failure(_LOG, "a corpus segment's lock was not rolled back before its connection closed", exc, level=logging.DEBUG)


def _every_segment_lock_held(cons: list[tuple[Segment, Any]]) -> bool:
    """Whether every segment connection still holds the lock :func:`delete_sources_if_empty` took on it (its BEGIN
    IMMEDIATE is still open). False when one is not in a transaction or cannot say (a closed connection raises): that
    file is no longer locked, another process could have committed a row for a source there since the checks, and the
    caller deletes nothing."""
    for _seg, con in cons:
        try:
            held = con.in_transaction is True
        except Exception as exc:  # noqa: BLE001 - not known is not held; the text stays in the debug log
            log_failure(_LOG, "a corpus segment's lock could not be confirmed before the delete", exc, level=logging.DEBUG)
            return False
        if not held:
            return False
    return True


def _source_columns() -> tuple[tuple[str, str], ...]:
    """Every (table, column) of a segment file that ``segment_schema.SHARED_REFERENCES`` lists as naming a source,
    ``articles.source_id`` first. That list is pinned against the models' FOREIGN KEYS only: a column that names a source
    without one (as a keyword mention's own ``source_id`` does) is read here only once it is added to the list by hand."""
    from src.database.segment_schema import SHARED_REFERENCES

    cols = sorted(tc for tc, shared_table in SHARED_REFERENCES.items() if shared_table == "sources")
    return tuple(sorted(cols, key=lambda tc: tc != ("articles", "source_id")))


def _named_in_segments(cons: list[tuple[Segment, Any]], source_id: int) -> str | None:
    """Whether any row of any opened segment names the source (row 741): "has_articles" when an article does; "unknown"
    when only another row does (a keyword mention whose own ``source_id`` is not its article's: no writer of this
    project makes one, and nothing in the file forbids it); None when no row does. Every column that names a source is
    read, each through its own index."""
    for table, column in _source_columns():
        # Names unquoted on purpose: SQLite reads a quoted name it does not know as a text value (no row, no error), and a
        # column the file lacks must raise here, which keeps every source ("unknown").
        sql = f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1"  # noqa: S608  # nosec B608 # names from SHARED_REFERENCES, a constant; the id is bound
        for _seg, con in cons:
            if con.execute(sql, (int(source_id),)).fetchone() is not None:
                return "has_articles" if table == "articles" else "unknown"
    return None


def delete_sources_if_empty(
    session: Any, source_ids: Iterable[int], *, may_delete: Callable[[Any], bool] | None = None, key: str | None = None
) -> dict[int, str]:
    """Delete each source that holds NO article in ANY corpus file (the shared file and every registered segment), that
    no other segment row names (:func:`_named_in_segments`, row 741), and for which ``may_delete(source)`` is true. Returns source id -> one of :data:`EMPTY_SOURCE_RESULTS`: "deleted"; "empty"
    (no article anywhere, kept by ``may_delete``); "has_articles"; "unknown" (kept: whether it may go could not be
    settled, see below); "gone" (no such source). Nothing is written anywhere unless some source is "deleted".

    "deleting a source reaches every segment, or nothing is deleted" (stage 4b). The locks, in the order a source delete
    takes them (segments, then the shared file, as ``_start`` does), all held until the shared commit:

    - the app's write gate (in-process only): no writer of THIS process runs meanwhile;
    - each segment a delete reaches, opened for writing with every check (:func:`_open_for_delete`) and locked with BEGIN
      IMMEDIATE: no process can commit a segment row while its count is read and the shared delete commits;
    - the shared file's write lock (:func:`_hold_shared_write_lock`), taken BEFORE any check: no process can commit a
      shared row (an article for the source, a new segment reservation) between the checks and the delete. The source
      row and the registry are read again under it (``populate_existing``: never the session's earlier copy), and a
      registry that changed since the segments were opened (a bulk load reserves without the gate) makes every source
      "unknown".

    "unknown" for EVERY source of the call (all or nothing: one failure keeps them all, with nothing written): a segment
    that cannot be opened or read, a bulk load's reserved one, the switch off with segments registered, the shared lock
    not had within :data:`SHARED_LOCK_WAIT_MS`, a registry that changed, the second guard below, a segment lock no
    longer held just before the commit (:func:`_every_segment_lock_held`), a failed flush or commit,
    or any other error. "unknown" for ONE source: a delete already in progress for it (an intent), left to that delete;
    or a segment row other than an article that names it (row 741; the shared file's mentions are not read: there a
    mention keeps its first source when its article moves, and goes with its article).
    The second guard: a delete whose cascade would take any article is rolled back. No
    intent is written: no segment row names a deleted source (every column that names one was read under the locks), so
    nothing is deleted in a segment. The segments are opened
    once for all the sources (one key derivation each on an encrypted corpus)."""
    from src.database.models import Article, Source
    from src.database.writer import connection_first, write_lock

    ids = sorted({int(s) for s in source_ids})
    unknown = dict.fromkeys(ids, "unknown")
    if not ids:
        return {}
    connection_first(session)
    with write_lock():
        cons: list[tuple[Segment, Any]] = []
        try:
            segs = segments_to_reach(session)
            cons = _open_all(segs, key)
            for _seg, con in cons:
                con.execute("BEGIN IMMEDIATE")
            _hold_shared_write_lock(session, ids[0])
            if [_shape(s) for s in segments_to_reach(session)] != [_shape(s) for s in segs]:
                session.rollback()
                return unknown
            out: dict[int, str] = {}
            doomed = []
            for sid in ids:
                source = session.get(Source, sid, populate_existing=True)
                if source is None:
                    out[sid] = "gone"
                    continue
                if read_intent(session, sid) is not None:
                    out[sid] = "unknown"
                    continue
                if session.query(Article.id).filter(Article.source_id == sid).first() is not None:
                    out[sid] = "has_articles"
                    continue
                named = _named_in_segments(cons, sid)
                if named is not None:
                    out[sid] = named
                    continue
                if may_delete is not None and not may_delete(source):
                    out[sid] = "empty"
                    continue
                out[sid] = "deleted"
                doomed.append(source)
            if not doomed:
                session.rollback()
                return out
            for source in doomed:
                session.delete(source)  # the delete-orphan cascade loads the articles it would take
            if any(isinstance(obj, Article) for obj in session.deleted):
                session.rollback()
                return unknown
            if not _every_segment_lock_held(cons):
                session.rollback()
                return unknown
            session.flush()
            session.commit()
            return out
        except Exception as exc:  # noqa: BLE001 - unknown: every source kept, nothing written; the text in the debug log
            with contextlib.suppress(Exception):
                session.rollback()
            log_failure(_LOG, "sources were kept: whether they are empty in every corpus file could not be read", exc,
                        level=logging.DEBUG)
            return unknown
        finally:
            try:
                for _seg, con in cons:  # one call per turn: the back-edge stays inside the cleanup around it (A-012)
                    _release_segment_lock(con)
            finally:
                _close_all(cons)


def delete_source_if_empty(
    session: Any, source_id: int, *, may_delete: Callable[[Any], bool] | None = None, key: str | None = None
) -> bool:
    """One source through :func:`delete_sources_if_empty`: True when it was deleted, False when it was kept."""
    return delete_sources_if_empty(session, [source_id], may_delete=may_delete, key=key).get(int(source_id)) == "deleted"


# --- the keyword prune ----------------------------------------------------------------------------------------------------


def _shape(s: Segment) -> tuple[int, str | None, str, int, int | None]:
    return (s.seg_no, s.file_name, s.state, s.id_lo, s.id_hi)


class SegmentKeywordUse:
    """Which keywords any segment still uses (a mention, or an article's top keyword), for the orphan-keyword prune. Every
    segment is opened read-only once (a keyed open pays a key derivation: once per pass, never once per chunk), and
    :meth:`close` closes them. Each question re-reads the registry first (the caller holds the gate for its chunk): a
    segment registered or changed since is opened too, so a rollover during the pass is never missed. A segment that
    cannot be read, or a bulk load's reserved one, raises :class:`SourceDeleteRefused` naming it, so a prune never deletes a
    keyword a segment it could not read might use."""

    def __init__(self, session: Any, *, key: str | None = None) -> None:
        self._session = session
        self._key = key
        self._cons: list[tuple[Segment, Any]] | None = None

    def _open(self) -> list[tuple[Segment, Any]]:
        from src.database import segment_open

        now = segments_to_reach(self._session)
        # Compared without the generation, which every write raises: a write is not a new segment to open.
        if self._cons is not None and [_shape(s) for s, _c in self._cons] == [_shape(s) for s in now]:
            return self._cons
        self.close()
        cons: list[tuple[Segment, Any]] = []
        try:
            for seg in now:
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
