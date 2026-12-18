"""The bulk-build index window (audit §9.2 item 5, ruling R23).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHAT THIS IS FOR. Every mention row written by ``index_article`` is maintained in the
primary key plus TEN secondary indexes on ``keyword_mentions``, and each when/where/who
row in up to three more. A corpus-sized re-index pays that per row. The bulk build drops
the droppable ones, loads, and rebuilds each index ONCE, sequentially -- which is the
audit's "step that changes the order of magnitude on this class of machine".

R23 PUTS IT ON THE LIVE STORE, not a working copy swapped in at twice the disk. That
decides the two hard problems this module exists to solve, and neither is the dropping:

**1. A CRASH MUST NOT COST AN INDEX.** Measured on this tree: of the 14 droppable
indexes, only FOUR are in ``maintenance.HOT_INDEXES``, the boot self-heal that recreates
missing hot indexes. The other TEN are created by ``create_all``/alembic, which never add
an index to an existing table -- so a process that died between the DROP and the rebuild
would leave them gone PERMANENTLY, with nothing in the tree to restore them, turning
every query that used them into a full scan over 27.7 GB, silently and forever. So this
module carries its own heal, and it is wired into the boot path.

**THE HEAL READS REALITY, NOT BOOKKEEPING.** The durable marker records the full set the
window MAY drop, once, before the first DROP -- never a running tally of what it did. The
heal then asks ``sqlite_master`` which of those are actually absent and creates those.
That is correct after a crash at ANY point, including between a DROP and its record,
which a tally is not. The one accounting rule left is the ordering: the marker is
committed BEFORE the first DROP, because a DROP with no marker is an index nobody knows
to restore.

**2. THE UNIQUE INDEXES ARE NEVER DROPPED**, and this is a correctness matter rather than
a caution. §9.2 item 5 says to drop "the ten secondary mention indexes and the seven
when/where/who indexes"; measured, those counts are right, but three of the seventeen are
UNIQUE -- ``ix_mention_keyword_article``, ``ix_amp_article_place`` and
``ix_ae_article_name_class``. They are not performance indexes, they are the constraints
that make "one mention row per (keyword, article)" true, and the bulk-insert path relies
on the collision they raise (pinned in tests/test_bulk_mention_insert.py). Dropping them
would let a load insert duplicates that no error reports and that the counters would then
faithfully double. Hence 14 droppable, not 17.

**THE DDL COMES FROM THE METADATA, NEVER A COPY.** ``CreateIndex`` compiles each index
from ``Base.metadata``, so the heal cannot drift from the models the way a second
hardcoded DDL table would. The measured failure this avoids is the one the repo already
knows: a hardcoded self-heal list that silently stopped matching the model.

NOT IN THIS MODULE, deliberately: the sorted-runs extraction and the load-in-key-order
half of item 5. Dropping indexes is worth having on its own, but a caller that DELETEs per
article (every current drain path does) MUST keep ``ix_mention_article`` or each delete
becomes a full scan -- which is why :func:`bulk_index_window` takes ``keep`` explicitly
rather than guessing.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateIndex, DropIndex

from src.monitoring.secret_scrub import log_failure
from src.utils.interrupts import kept

_LOG = logging.getLogger(__name__)

# The ``derived_meta`` key. Its value is the ISO instant the window opened plus the
# newline-joined set it may have dropped -- flat text, because derived_meta.value is a
# String(255)-shaped key/value store and a JSON blob here would outgrow it.
BULK_BUILD_KEY = "bulk_build_open"

# The tables whose per-row index maintenance the bulk build exists to remove.
_MENTION_TABLE = "keyword_mentions"
_WWW_TABLES = ("article_mentioned_dates", "article_mentioned_places", "article_entities")

# The one index a per-article DELETE path cannot lose: index_article does
# `DELETE FROM keyword_mentions WHERE article_id = ?` once per article, which without
# this index is a full scan of the mention table PER ARTICLE -- a cure far worse than
# the disease. Callers that delete per article pass this in ``keep``.
ARTICLE_DELETE_INDEX = "ix_mention_article"


def _target_tables() -> tuple[str, ...]:
    return (_MENTION_TABLE, *_WWW_TABLES)


def droppable_indexes(*, keep: Iterable[str] = ()) -> list[str]:
    """The index names the bulk build may drop, sorted, UNIQUE ones excluded.

    Derived from the live metadata rather than listed, so a new index on these tables is
    covered the day it lands instead of the day someone remembers this file.
    """
    from src.database.models import Base

    keep = set(keep)
    out: list[str] = []
    for name, table in Base.metadata.tables.items():
        if name not in _target_tables():
            continue
        for index in table.indexes:
            if index.unique:
                continue  # a constraint, not a performance index -- see the module note
            if index.name in keep:
                continue
            out.append(str(index.name))
    return sorted(out)


def _index_by_name(name: str):
    from src.database.models import Base

    for table_name, table in Base.metadata.tables.items():
        if table_name not in _target_tables():
            continue
        for index in table.indexes:
            if index.name == name:
                return index
    return None


def _existing_indexes(conn) -> set[str]:
    return {
        r[0]
        for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type='index'")).fetchall()
    }


# --- the durable marker ----------------------------------------------------- #


def read_state(session: Session) -> dict | None:
    """``{"since": iso, "planned": [names]}`` while a bulk build is open, else ``None``.

    Degrades toward OPEN on an unreadable store: a read that failed cannot support the
    claim that no indexes are missing, and the cost of a false "open" is one redundant
    heal pass, against a false "closed" costing ten indexes nobody restores.
    """
    from src.database.models import DerivedMeta

    try:
        row = session.get(DerivedMeta, BULK_BUILD_KEY)
    except Exception as exc:  # noqa: BLE001 - an unreadable marker cannot prove the store is whole
        log_failure(_LOG, "bulk-build marker unreadable; treating as OPEN", exc, level=logging.WARNING)
        return {"since": "unknown", "planned": []}
    if row is None:
        return None
    parts = (row.value or "").split("\n")
    return {"since": parts[0] if parts else "", "planned": [p for p in parts[1:] if p]}


def open_state(session: Session, planned: Iterable[str], *, now=None) -> str:
    """Record the set this window MAY drop, and COMMIT before any DROP runs.

    The commit is the whole guarantee: an index dropped with no durable record of it is
    an index the heal will never look for.
    """
    from src.database.models import DerivedMeta
    from src.database.writer import connection_first, write_lock

    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    payload = "\n".join([stamp, *sorted(planned)])
    connection_first(session)  # the connection, then the gate (writer.connection_first)
    with write_lock():
        row = session.get(DerivedMeta, BULK_BUILD_KEY)
        if row is None:
            session.add(DerivedMeta(key=BULK_BUILD_KEY, value=payload))
        else:
            row.value = payload
        session.commit()
    return stamp


def close_state(session: Session) -> bool:
    """Clear the marker. Returns True when one was removed.

    Only :func:`_rebuild_missing` may call this, and only once every planned index is
    present -- the marker outliving a finished build costs a redundant heal, while
    clearing it early costs the indexes it was protecting.
    """
    from src.database.models import DerivedMeta
    from src.database.writer import connection_first, write_lock

    connection_first(session)
    with write_lock():
        row = session.get(DerivedMeta, BULK_BUILD_KEY)
        if row is None:
            return False
        session.delete(row)
        session.commit()
    return True


# --- the disclosure R23 requires -------------------------------------------- #


def rebuild_progress(session: Session) -> dict:
    """"Rebuilding, N of M" -- counted from the store, never from a tally.

    ``done``/``total`` describe the PLANNED set of this window: how many of the indexes
    it may have dropped are present again. A caller showing progress therefore shows a
    measured fact about the store, not a counter something remembered to increment.
    """
    state = read_state(session)
    if state is None:
        return {"rebuilding": False, "done": 0, "total": 0, "missing": [], "since": None}
    planned = list(state["planned"])
    conn = session.connection()
    existing = _existing_indexes(conn)
    missing = [n for n in planned if n not in existing]
    return {
        "rebuilding": True,
        "done": len(planned) - len(missing),
        "total": len(planned),
        "missing": missing,
        "since": state["since"],
    }


# --- dropping and rebuilding ------------------------------------------------ #


def _drop(session: Session, names: list[str]) -> list[str]:
    from src.database.writer import write_lock

    dropped: list[str] = []
    conn = session.connection()  # the connection first, then the gate (writer.connection_first)
    with write_lock():
        existing = _existing_indexes(conn)
        for name in names:
            if name not in existing:
                continue
            index = _index_by_name(name)
            if index is None:
                continue
            conn.execute(DropIndex(index))
            dropped.append(name)
        session.commit()
    if dropped:
        _LOG.info("bulk build dropped %d index(es): %s", len(dropped), ", ".join(dropped))
    return dropped


def _rebuild_missing(
    session: Session,
    planned: list[str],
    *,
    on_progress: Callable[[int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> list[str]:
    """Recreate every planned index the store is missing, ONE AT A TIME.

    Sequential and each in its own transaction on purpose: a single CREATE INDEX over a
    corpus-sized table is already a long write-locked operation, and batching several
    into one transaction would hold the gate for their sum while making a crash lose all
    of them instead of the one in flight.

    THE SORT STAYS IN MEMORY (R825 point 4). A CREATE INDEX sorts every key of the table,
    and with ``temp_store=FILE`` SQLite spills that sort to temporary files that SQLCipher
    does NOT encrypt: measured on SQLCipher 4.20.0 community, an encrypted store's index
    build over 1.5 M rows of marker text left the marker in plaintext in 15 of 16 reads of
    the unlinked sorter files (up to 37 MB each), and none with ``temp_store=MEMORY``. Every
    app connection already sets MEMORY (src/database/session.py); it is set again here,
    on the connection that runs the build, so no future change to the connection defaults
    can send an index build's plaintext keys to disk. The caller that opens a window checks
    the memory first (:func:`drain_window_plan`).

    ``on_progress(present, total)`` is told after each index, counted from the store. ``should_stop`` (row 1110: an import asked the
    heal to step aside) is asked BETWEEN two indexes, never during one: an index is built whole or not at all, and what is left stays
    named by the marker for the next heal or drain.
    """
    from src.database.writer import write_lock

    created: list[str] = []
    for name in planned:
        if should_stop is not None and should_stop():
            break
        index = _index_by_name(name)
        if index is None:
            _LOG.warning("bulk build cannot rebuild unknown index %s", name)
            continue
        conn = session.connection()  # the connection first, then the gate: the commit below gave the last one back
        with write_lock():
            if name in _existing_indexes(conn):
                continue
            conn.exec_driver_sql("PRAGMA temp_store=MEMORY")
            conn.execute(CreateIndex(index))
            session.commit()
        created.append(name)
        _LOG.info("bulk build rebuilt %s (%d/%d)", name, len(created), len(planned))
        if on_progress is not None:
            try:
                present = _existing_indexes(session.connection())
                on_progress(sum(1 for n in planned if n in present), len(planned))
            except Exception as exc:  # noqa: BLE001 - a progress line never stops a rebuild
                _LOG.debug("bulk build progress report failed (%s)", type(exc).__name__)
    return created


@contextmanager
def bulk_index_window(
    session: Session, *, keep: Iterable[str] = (), reason: str = ""
) -> Iterator[list[str]]:
    """Drop the droppable indexes for the duration, then rebuild them.

    ``keep`` is explicit and has no safe default beyond "keep nothing extra": a caller
    that DELETEs per article MUST pass ``{ARTICLE_DELETE_INDEX}``, because without it each
    delete scans the whole mention table. Guessing that on the caller's behalf is how a
    performance change becomes a catastrophic one.

    The rebuild runs in a ``finally``, so an exception inside the window does not leave
    the store stripped. If the rebuild itself fails, the marker STAYS and the boot heal
    finishes the job -- the failure modes all converge on "an index is missing and
    something durable knows it".
    """
    planned = droppable_indexes(keep=keep)
    if not planned:
        yield []
        return
    open_state(session, planned, now=None)
    _LOG.info("bulk build window open (%s): %d index(es)", reason or "no reason given", len(planned))
    try:
        dropped = _drop(session, planned)
        yield dropped
    finally:
        try:
            _rebuild_missing(session, planned)
            conn = session.connection()
            if not [n for n in planned if n not in _existing_indexes(conn)]:
                close_state(session)
            else:
                _LOG.warning("bulk build left index(es) missing; the boot heal will finish them")
        except Exception as exc:  # noqa: BLE001 - the marker outliving us is the recovery path
            log_failure(_LOG, "bulk build rebuild failed; marker left open for the heal", exc, level=logging.WARNING)


# --- the boot self-heal ----------------------------------------------------- #


def heal_bulk_build(engine: Engine, *, inline: bool = True) -> list[str]:
    """Finish an interrupted bulk build. Returns the indexes created.

    ``inline=False`` (what ``init_db`` passes since R825 (b)) builds NOTHING: it reads the marker and logs
    what is owed, and the background heal (:func:`start_heal`, started by the boot sequence's re-index step)
    rebuilds it with its progress shown and its memory checked.

    This is the half that makes R23's live-store choice survivable. It exists because
    ``maintenance.ensure_hot_indexes`` covers only 4 of the 14 droppable indexes -- the
    other 10 are created by ``create_all``/alembic, neither of which adds an index to an
    existing table, so without this a crash mid-rebuild loses them for good.

    Idempotent and cheap when nothing is wrong: one ``derived_meta`` read, and no DDL at
    all unless an index the marker named is genuinely absent.
    """
    if engine.url.get_backend_name() != "sqlite":
        return []
    from sqlalchemy.orm import sessionmaker

    maker = sessionmaker(bind=engine, future=True)
    session = maker()
    try:
        state = read_state(session)
        if state is None:
            return []
        planned = list(state["planned"])
        if not planned:
            # An unreadable marker reports OPEN with no planned set; there is nothing to
            # create from that, and inventing the full droppable set could recreate an
            # index a future caller deliberately retired.
            _LOG.warning("bulk-build marker present but unusable; not inventing a plan")
            return []
        if not inline:
            present = _existing_indexes(session.connection())
            missing = kept(planned, lambda n: n not in present)  # a frame of its own: init_db reaches this (tests/test_loop_heads_reach.py)
            _LOG.warning(
                "a bulk build is open: %d keyword index(es) owed, rebuilt in the background after the start-up checks",
                len(missing),
            )
            return []
        created = _rebuild_missing(session, planned)
        conn = session.connection()
        if not kept(planned, lambda n: n not in _existing_indexes(conn)):  # a frame of its own: src/utils/interrupts.py
            close_state(session)
        if created:
            _LOG.warning(
                "boot heal finished an interrupted bulk build: recreated %d index(es): %s",
                len(created),
                ", ".join(created),
            )
        return created
    finally:
        session.close()


# --- the post-import drain's span (R825, D46 (a)) and the background heal --- #
#
# R825 (2026-11-24, row 407, R824 step 2) gives the window its caller: ONE exclusive run of the
# post-import re-index drain (``backup_v2._reindex_resume_worker``), opened only when that run's
# backlog is a large enough share of the corpus, and only when the rebuild's sort fits in memory.
# Nothing else opens it: an update never rebuilds anything, and the window never opens outside the
# drain. A later segment seal (D47, R96) replaces it.
#
# THE HEAL MOVED OUT OF ``init_db`` (R825 (b)). The window's indexes are rebuilt in the background,
# by :data:`HEAL_JOB` (a task-manager job with "rebuilding the keyword indexes: N of M"), never as a
# CREATE INDEX inside the call that opens the database: reads stay correct while they are missing,
# because the unique indexes and ``ix_mention_article`` are never dropped, so a missing index makes a
# read slower and never different. The marker stays until every planned index is present.

#: What the drain keeps besides the unique indexes: ``index_article`` deletes and reads per article.
#: The when/where/who tables need nothing more: each has a unique constraint leading with
#: ``article_id`` (``uq_amd_article_date``, ``ix_amp_article_place``, ``ix_ae_article_name_class``).
DRAIN_KEEP: tuple[str, ...] = (ARTICLE_DELETE_INDEX,)

#: The share a drain run must add before the window opens: the mention rows its backlog will write (the
#: backlog articles at the corpus's own mentions per article) against the mention rows the store holds. MEASURED on
#: the REAL drain (``_reindex_resume_worker``, one worker, 2 CPUs, 2026-11-24), a store of 20,000 indexed articles
#: (2.05M mention rows) with a merged backlog, live indexes (main) vs the window (row 407):
#:   encrypted (SQLCipher): 10% 93.5 vs 105.2 s (window 12.5% SLOWER), 37% 270.0 vs 260.7 s (3.4% faster),
#:                          100% 484.1 vs 435.6 s (10.0% faster); break-even about 23%.
#:   plaintext:             10% 85.4 vs 93.2 s (window 9.1% slower), 37% 255.1 vs 236.2 s (7.4% faster),
#:                          100% 454.1 vs 422.4 s (7.0% faster); break-even about 18%.
#: The drain is dominated by extraction, so the insert-only bench (``scripts/bench_bulk_window.py``: 4% break-even,
#: 6x at 50%) overstated the gain. The user's corpus is encrypted, and between 23% and about 40% the gain is within
#: run-to-run noise, so the window opens only when the backlog at least DOUBLES the store (a restore into a near
#: empty one), where it measurably wins; below that the drain keeps the live indexes and claims no speed-up.
DRAIN_WINDOW_MIN_FRACTION: float = 1.0

#: The same share when the main store file is LARGER than the machine's RAM or cgroup limit (row 407c), so the operating
#: system cannot keep it cached and every live index update can become a random read. MEASURED (row 407b, the real
#: encrypted drain, one worker, 2026-11-24) on 10.25M mention rows (2.8 GB) inside a 2 GB memory cgroup, page cache
#: included: 6% 388.7 vs 407.4 s (window 4.8% SLOWER), 20% 1293.5 vs 1049.1 s (window 18.9% faster); break-even about
#: 8 to 10%. The same store held in RAM: 6% 312.6 vs 379.2 s (window 21% slower), 20% 1087.7 vs 975.1 s (10.4%
#: faster). 0.15 is about 1.5 to 2 times the capped break-even. The cap slowed main only 1.2x where the user's 41 GB
#: store measured 5.5x (row 412), so the gain there is likely larger than measured here.
DRAIN_WINDOW_MIN_FRACTION_OVER_RAM: float = 0.15


def drain_threshold(session: Session) -> dict:
    """Which break-even share applies to this drain run, and why (row 407c), read once at the run's start:
    ``{"min_fraction", "basis", "store_bytes", "ram_bytes"}``. :data:`DRAIN_WINDOW_MIN_FRACTION_OVER_RAM` only when
    BOTH readings were made and the main store file is larger than the RAM that can cache it (physical, or a smaller
    cgroup limit); otherwise
    :data:`DRAIN_WINDOW_MIN_FRACTION` (an unread figure declines the lower share: the window is optional)."""
    store_bytes: int | None = None
    ram_bytes: int | None = None
    try:
        # The bind's own path (the app engine keeps its URL truthful beside its creator). A path with ``?`` or ``%`` that
        # SQLAlchemy parses differently from ``session.DB_FILE`` stats no file and keeps the default share. Only the main
        # file is measured: the write-ahead log is held small at rest (``wal_size_limit_bytes``).
        db_path = getattr(getattr(session.get_bind(), "url", None), "database", None)
        if db_path and db_path != ":memory:":
            store_bytes = int(os.stat(db_path).st_size)  # a stat, never an open of the live store (R789)
    except Exception:  # noqa: BLE001 - an unread size keeps the default share
        store_bytes = None
    try:
        # The machine's RAM, or a smaller cgroup memory limit (R302): a container's limit also caps the page cache, which is
        # what the 407b measurement varied (a 2 GB cgroup on a 15 GB machine).
        from src.config.memory_budget import budget_ram_mb

        mb = budget_ram_mb()[0]
        ram_bytes = int(mb * 1024 * 1024) if mb else None
    except Exception:  # noqa: BLE001 - an unread RAM keeps the default share
        ram_bytes = None
    if store_bytes is None:
        basis, share = "store_size_unread", DRAIN_WINDOW_MIN_FRACTION
    elif ram_bytes is None:
        basis, share = "ram_unread", DRAIN_WINDOW_MIN_FRACTION
    elif store_bytes > ram_bytes:
        basis, share = "store_larger_than_ram", DRAIN_WINDOW_MIN_FRACTION_OVER_RAM
    else:
        basis, share = "store_fits_in_ram", DRAIN_WINDOW_MIN_FRACTION
    _LOG.info(
        "drain index window threshold %.2f (%s; store %s bytes, physical RAM %s bytes)",
        share, basis, store_bytes if store_bytes is not None else "unread", ram_bytes if ram_bytes is not None else "unread",
    )
    return {"min_fraction": share, "basis": basis, "store_bytes": store_bytes, "ram_bytes": ram_bytes}

#: Memory the sort of the widest dropped index holds per mention row, under ``temp_store=MEMORY``
#: (each index is built on its own, so the widest one is the peak). Measured again 2026-11-29 (row 495), each build in
#: a fresh process so its high-water mark starts at its own baseline: the widest rebuild (``ix_mention_covering``) adds
#: 187 MB at 2M rows, 675 MB at 10M and 1,285 MB at 20M, i.e. the connection's 64 MiB page cache plus about 64 bytes a
#: row, flat across page size, encryption and keyword skew (docs/research/storage/INDEX_SORT_MEMORY_2026-11-29.md). The
#: earlier "about 41 bytes" (read at 2-3M rows, baseline not recorded) is replaced. 96 is 1.5 times the measured sort;
#: the cache is bounded and already inside the app's resident set. Pinned at >= 1.4 times the measured figure by
#: tests/test_bulk_rebuild_memory_gate_row495.py.
RAM_BYTES_PER_MENTION: int = 96

#: Free bytes asked per mention row on the database's volume for the rebuild: every dropped index
#: goes to the write-ahead log, then into the file. Measured: the
#: eight dropped mention indexes hold 165 bytes a row (the store VACUUMed with and without them, 300k and
#: 20k rows alike). A rebuild writes each index to the write-ahead log before the file, so 400 covers all of
#: them plus the largest one's log copy, with room.
DISK_BYTES_PER_MENTION: int = 400

#: Mentions per article when the corpus has none yet to measure it by (~98, measured on main for
#: REPORT-2: 2,000 synthetic 690-word articles).
MENTIONS_PER_ARTICLE_FALLBACK = 98

HEAL_JOB_KIND = "keyword-indexes"
HEAL_LABEL = "Rebuilding the keyword indexes"
#: The task-manager line while the indexes are rebuilt (keyed x12).
FRAME_REBUILDING = "rebuilding the keyword indexes: {index} of {total}"
#: The line when the rebuild waits, naming only what was short (keyed x12; whole MB).
_WAIT_TAIL = " Search stays correct but slower; the app tries again every few minutes and at its next start."
FRAME_WAITING_MEMORY = (
    "The keyword indexes were not rebuilt yet: there is not enough free memory ({free} MB free, about {needed} MB needed)."
    + _WAIT_TAIL
)
FRAME_WAITING_DISK = (
    "The keyword indexes were not rebuilt yet: there is not enough free disk space ({free} MB free, about {needed} MB needed)."
    + _WAIT_TAIL
)
FRAME_WAITING_BOTH = (
    "The keyword indexes were not rebuilt yet: there is not enough free memory ({ram_free} MB free, about {ram_needed} MB "
    "needed) and not enough free disk space ({disk_free} MB free, about {disk_needed} MB needed)." + _WAIT_TAIL
)
#: The line when the storage guard (R398) holds writes, so the rebuild waits with the marker kept (row 411, keyed x12).
FRAME_WAITING_GUARD = (
    "The keyword indexes were not rebuilt yet: writing to the database is paused because its storage needs attention."
    + _WAIT_TAIL
)
#: Row 567: the window is open and nothing rebuilds it now, for a reason the lines above do not name (keyed x12).
FRAME_WAITING_IMPORT = "The keyword indexes were not rebuilt yet: they wait for the running import to finish." + _WAIT_TAIL
FRAME_WAITING_FAILED = "The keyword indexes were not rebuilt yet: the last rebuild did not finish." + _WAIT_TAIL
FRAME_WAITING_RETRY = "The keyword indexes were not rebuilt yet: the rebuild starts again within a few minutes."
FRAMES_WAITING = (
    FRAME_WAITING_MEMORY, FRAME_WAITING_DISK, FRAME_WAITING_BOTH, FRAME_WAITING_GUARD,
    FRAME_WAITING_IMPORT, FRAME_WAITING_FAILED, FRAME_WAITING_RETRY,
)

# --- why an open window is not being rebuilt now (row 567) ------------------------------------------------------ #

#: The reasons :func:`window_status` gives, in the order they are asked.
WAIT_REASONS = ("import", "guard", "memory", "disk", "memory_and_disk", "failed", "retry")

_WAIT_LOCK = threading.Lock()
#: The last reason a rebuild in THIS process stopped short (``finish_window``, the retry loop): never read from a file,
#: so after a restart it starts empty and the window reads "retry" until the first pass says otherwise.
_LAST_WAIT: dict = {"reason": None, "at": None}


def note_wait(reason: str | None) -> None:
    """Record why the last rebuild stopped short (``None`` when it finished). Never raises."""
    with _WAIT_LOCK:
        _LAST_WAIT["reason"] = reason
        _LAST_WAIT["at"] = datetime.now(UTC).isoformat(timespec="seconds") if reason else None


def _room_reason(room: dict) -> str:
    short = set(room.get("short_on", []))
    if short >= {"memory", "database"}:
        return "memory_and_disk"
    return "disk" if "database" in short else "memory"


def _import_running(*, unreadable: bool = False) -> bool:
    """An import holds the machine: the queue runs, a restore's exclusive window is open, or a committing restore holds job
    starts (row 383). ``unreadable`` is the answer when a reading fails: False for a note (a view never fails), True for the
    retry's gate, which must not start a writer on a guess (lane D's read of row 567)."""
    try:
        from src.jobs.background import restore_hold_open

        if restore_hold_open():
            return True
    except Exception:  # noqa: BLE001
        if unreadable:
            return True
    try:
        from src.backup.import_queue import get_import_queue

        if get_import_queue().status().get("state") == "running":
            return True
    except Exception:  # noqa: BLE001
        if unreadable:
            return True
    try:
        from src.scheduler.runner import exclusive_window_open

        return bool(exclusive_window_open())
    except Exception:  # noqa: BLE001
        return unreadable


def _guard_holds() -> bool:
    """The storage guard's latch as it stands, WITHOUT taking new readings (a keyword view asks this per request)."""
    try:
        from src.scheduler.storage_guard import storage_guard

        return bool(storage_guard.enabled() and storage_guard.engaged)
    except Exception:  # noqa: BLE001
        return False


def _running_rebuilder() -> str | None:
    """``"drain"`` or ``"heal"`` when one of them runs now, else None."""
    try:
        from src.jobs.background import get_job

        for kind, name in (("reindex-resume", "drain"), (HEAL_JOB_KIND, "heal")):
            job = get_job(kind)
            if job is not None and job.status().get("state") == "running":
                return name
    except Exception:  # noqa: BLE001
        pass
    return None


def waiting_reason() -> str:
    """Why an open window is not being rebuilt right now: one of :data:`WAIT_REASONS`. Cheap (job states, the guard's
    latch, the in-memory record), so a keyword view may ask it per request."""
    if _import_running():
        return "import"
    if _guard_holds():
        return "guard"
    with _WAIT_LOCK:
        last = _LAST_WAIT["reason"]
    return last if last in ("memory", "disk", "memory_and_disk", "failed") else "retry"


def window_status(session: Session) -> dict | None:
    """The window as counts and a reason, or None when no window is open. Never raises; never a path or a name.

    ``{"since", "planned", "absent", "rebuilding": "drain"|"heal"|None, "waiting": reason|None}``; ``absent`` is None
    when the schema could not be read, and an unusable marker reads as open with ``planned`` 0."""
    state = read_state(session)
    if state is None:
        return None
    planned = list(state["planned"])
    absent: int | None
    try:
        have = _existing_indexes(session.connection())
        absent = sum(1 for n in planned if n not in have)
    except Exception:  # noqa: BLE001
        absent = None
    rebuilder = _running_rebuilder()
    return {
        "since": state["since"], "planned": len(planned), "absent": absent,
        "rebuilding": rebuilder, "waiting": None if rebuilder else waiting_reason(),
    }



def guard_waiting_line():
    """The task-manager line for a rebuild the storage guard holds back (row 411): a ``Framed`` with no values."""
    from src.jobs.background import Framed

    return Framed(FRAME_WAITING_GUARD, FRAME_WAITING_GUARD)


def mention_rows_bound(session: Session) -> int:
    """The largest mention id: an upper bound on the rows, read from the primary key without touching a row."""
    return int(session.execute(text("SELECT COALESCE(MAX(id), 0) FROM keyword_mentions")).scalar() or 0)


def rebuild_preflight(session: Session, rows: int) -> dict:
    """Is there room to rebuild the dropped indexes over ``rows`` mention rows? The same two readings as the
    article-list build (``database/article_indexes.preflight``): free space on the database's volume, and the
    memory available against the sort plus the memory guard's floor. ``sufficient`` is ``None`` when neither
    figure could be read. Never uses a temporary file (see :func:`_rebuild_missing`)."""

    from src.database.article_indexes import _available_ram_bytes, _floor_bytes, _free

    rows = max(0, int(rows))
    ram_needed = rows * RAM_BYTES_PER_MENTION
    disk_needed = rows * DISK_BYTES_PER_MENTION
    floor = _floor_bytes()
    db_path = getattr(getattr(session.get_bind(), "url", None), "database", None)
    free = _free((os.path.dirname(os.path.abspath(db_path)) if db_path else None) or ".")
    available = _available_ram_bytes()
    out: dict = {
        "rows": rows, "ram_needed_bytes": ram_needed, "ram_floor_bytes": floor, "ram_available_bytes": available,
        "disk_needed_bytes": disk_needed, "disk_free_bytes": free,
    }
    if free is None and available is None:
        out["sufficient"] = None
        return out
    short: list[str] = []
    if free is not None and free < disk_needed:
        short.append("database")
    if available is not None and available < ram_needed + floor:
        short.append("memory")
    out["sufficient"] = not short
    if short:
        out["short_on"] = short
    return out


def waiting_line(room: dict):
    """The task-manager line for a rebuild that waits: a ``Framed`` naming only the reading(s) that fell short,
    in whole MB (the need rounded up)."""
    from src.jobs.background import Framed

    short = set(room.get("short_on", []))

    def mb(b) -> int:
        return int(b or 0) // 1_000_000

    def up(b) -> int:
        return -(-int(b or 0) // 1_000_000)

    ram = {"free": mb(room.get("ram_available_bytes")), "needed": up(int(room.get("ram_needed_bytes") or 0) + int(room.get("ram_floor_bytes") or 0))}
    disk = {"free": mb(room.get("disk_free_bytes")), "needed": up(room.get("disk_needed_bytes"))}
    if short >= {"memory", "database"}:
        frame, values = FRAME_WAITING_BOTH, {
            "ram_free": ram["free"], "ram_needed": ram["needed"], "disk_free": disk["free"], "disk_needed": disk["needed"],
        }
    elif "database" in short:
        frame, values = FRAME_WAITING_DISK, disk
    else:
        frame, values = FRAME_WAITING_MEMORY, ram
    return Framed(frame.format(**values), frame, **values)


def drain_window_plan(session: Session, backlog_articles: int) -> dict:
    """Whether one drain run opens the window, and why (R825). ``open`` is True only when the mention rows
    the run's backlog will write are at least the run's share (:func:`drain_threshold`: :data:`DRAIN_WINDOW_MIN_FRACTION`,
    or :data:`DRAIN_WINDOW_MIN_FRACTION_OVER_RAM` for a store larger than RAM) of the mention rows AND the rebuild's
    memory and space were READ and suffice: opening is optional, so an unknown figure declines it (the heal, which
    has no choice, goes ahead on an unknown)."""
    backlog = max(0, int(backlog_articles))
    out: dict = {"open": False, "backlog_articles": backlog, "min_fraction": DRAIN_WINDOW_MIN_FRACTION}
    if backlog == 0:
        out["reason"] = "no_backlog"
        return out
    if read_state(session) is not None:
        out["reason"] = "window_already_open"
        return out
    threshold = drain_threshold(session)
    out["min_fraction"] = threshold["min_fraction"]
    out["threshold"] = threshold
    rows = mention_rows_bound(session)
    # The articles already indexed: every article but the backlog (counted from the articles, not the stamps,
    # which an install older than R24 lacks for most of its corpus and would make a small backlog look large).
    indexed = max(int(session.execute(text("SELECT COUNT(*) FROM articles")).scalar() or 0) - backlog, 0)
    per_article = (rows / indexed) if (rows and indexed) else MENTIONS_PER_ARTICLE_FALLBACK
    projected = int(backlog * per_article)
    # The projected new mention rows against the mention rows the store holds (the bench's N / E). None when it
    # holds none yet: the whole corpus is the backlog (and None, unlike inf, survives JSON).
    fraction = round(projected / rows, 4) if rows else None
    out.update(mention_rows_bound=rows, indexed_articles=indexed, fraction=fraction, projected_rows=projected)
    if fraction is not None and fraction < threshold["min_fraction"]:
        out["reason"] = "below_break_even"
        return out
    room = rebuild_preflight(session, rows + projected)
    out["preflight"] = room
    if room.get("ram_available_bytes") is None or room.get("disk_free_bytes") is None:
        # Opening is optional: BOTH readings must have been made (the heal, which has no choice, goes ahead on one).
        out["reason"] = "room_not_measured"
        return out
    if room.get("sufficient") is not True:
        out["reason"] = "not_enough_room"
        return out
    out["open"] = True
    out["reason"] = "open"
    return out


def open_window(session: Session, *, keep: Iterable[str] = DRAIN_KEEP, reason: str = "") -> list[str]:
    """Record the marker (committed first), then drop. Returns the planned set; the caller ends the window
    with :func:`finish_window`, or leaves it to the heal."""
    planned = droppable_indexes(keep=keep)
    if not planned:
        return []
    open_state(session, planned, now=None)
    _LOG.info("bulk build window open (%s): %d index(es)", reason or "no reason given", len(planned))
    _drop(session, planned)
    return planned


def finish_window(
    session: Session,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Rebuild whatever the open marker names and the store lacks, then clear the marker. Never raises.

    ``complete`` is True only when no marker is left. When the memory or the space for the sort is short,
    nothing is built, the marker stays (``waiting`` carries the figures) and the indexes are rebuilt later:
    an index is never claimed present that is not, and a sort is never sent to a temporary file. ``should_stop`` (row 1110) ends the
    rebuild between two indexes: ``paused`` True, the marker kept, nothing reported failed."""
    try:
        state = read_state(session)
        if state is None:
            return {"complete": True, "created": []}
        planned = list(state["planned"])
        if not planned:
            note_wait("failed")
            return {"complete": False, "created": [], "reason": "marker_unusable"}
        missing = [n for n in planned if n not in _existing_indexes(session.connection())]
        if missing:
            room = rebuild_preflight(session, mention_rows_bound(session))
            if room.get("sufficient") is False:
                _LOG.warning("keyword indexes not rebuilt yet: short on %s; the marker stays", ", ".join(room["short_on"]))
                note_wait(_room_reason(room))
                return {"complete": False, "created": [], "missing": missing, "waiting": room}
            if on_progress is not None:
                on_progress(len(planned) - len(missing), len(planned))  # the line shows from the first index, not after it
        # Latched: the answer the rebuild stopped on is the one reported, even if the ask is withdrawn afterwards (row 1110).
        stopped: list[bool] = [False]

        def _stop_latched() -> bool:
            stopped[0] = stopped[0] or bool(should_stop is not None and should_stop())
            return stopped[0]

        created = _rebuild_missing(session, planned, on_progress=on_progress, should_stop=_stop_latched)
        left = [n for n in planned if n not in _existing_indexes(session.connection())]
        if left and stopped[0]:
            return {"complete": False, "created": created, "missing": left, "paused": True}
        if left:
            note_wait("failed")
            return {"complete": False, "created": created, "missing": left}
        close_state(session)
        note_wait(None)
        return {"complete": True, "created": created}
    except Exception as exc:  # noqa: BLE001 - the marker outliving us is the recovery path
        log_failure(_LOG, "keyword index rebuild failed; the marker stays for the heal", exc, level=logging.WARNING)
        note_wait("failed")
        return {"complete": False, "created": [], "reason": type(exc).__name__}


def _storage_guard_engaged() -> bool:
    """The storage guard (R398) holds: a rebuild writes every index through the write-ahead log, so it waits, the marker
    kept, as the drain's batches do. An unreadable guard is not a reason to wait."""
    try:
        from src.scheduler.storage_guard import storage_guard

        return bool(storage_guard.engaged_now())
    except Exception:  # noqa: BLE001
        return False


def owed_waiting_line(engine: Engine | None = None):
    """The waiting line for an open window that NOTHING is rebuilding now, else None: read from the store and the
    same two readings each time, never remembered from a finished job (a finished job's row is not listed, so a
    line written only to it would vanish as it was written). For the task manager's own row. Never raises."""
    try:
        from src.jobs.background import get_job, import_pause_open

        for kind in (HEAL_JOB_KIND, "reindex-resume"):
            job = get_job(kind)
            state = job.status().get("state") if job is not None else None
            # Row 1110: a heal paused for an import has its own "paused" row while the import runs: one row, not two.
            if state == "running" or (state == "paused" and import_pause_open()):
                return None
        if engine is None:
            from src.database import session as _s

            engine = _s.engine
        from sqlalchemy.orm import sessionmaker

        s = sessionmaker(bind=engine, future=True)()
        try:
            state = read_state(s)
            if state is None or not state["planned"]:
                return None
            if not [n for n in state["planned"] if n not in _existing_indexes(s.connection())]:
                return None
            if _storage_guard_engaged():
                return guard_waiting_line()
            room = rebuild_preflight(s, mention_rows_bound(s))
        finally:
            s.close()
        if room.get("sufficient") is False:
            return waiting_line(room)
        # Row 567: the window is open, indexes are missing and nothing rebuilds them: say why, never nothing (a missing
        # line read as "nothing owed" while the keyword views were still slow).
        from src.jobs.background import Framed

        frame = {"import": FRAME_WAITING_IMPORT, "failed": FRAME_WAITING_FAILED}.get(waiting_reason(), FRAME_WAITING_RETRY)
        return Framed(frame, frame)
    except Exception as exc:  # noqa: BLE001 - the task manager never fails for a row
        log_failure(_LOG, "could not read the keyword index window for the task manager", exc, level=logging.INFO)
        return None


def _heal_worker(ctx, **_kw) -> dict:
    from src.database.session import session_scope
    from src.jobs.background import Framed

    def _progress(done: int, total: int) -> None:
        ctx.set_progress(done=done, total=total, detail=Framed(
            FRAME_REBUILDING.format(index=min(done + 1, total), total=total), FRAME_REBUILDING,
            index=min(done + 1, total), total=total,
        ))

    from src.database.corpus_lease import corpus_lease

    # Under the corpus lease, as every corpus writer: a restore's swap waits for the rebuild rather than landing
    # under it (the restore also refuses while this job runs: it is a writer it may not stop).
    with corpus_lease(HEAL_JOB_KIND), session_scope() as session:
        state = read_state(session)
        if state is None:
            return {"complete": True, "created": []}
        if _storage_guard_engaged():
            ctx.set_progress(detail=guard_waiting_line())
            return {"complete": False, "created": [], "reason": "storage_guard_engaged"}
        out = finish_window(session, on_progress=_progress, should_stop=lambda: ctx.stopping)
    if out.get("waiting"):
        ctx.set_progress(detail=waiting_line(out["waiting"]))
    return out


def _heal_job():
    from src.jobs.background import BackgroundJob, register_job

    # Row 1110: the app starts the heal by itself (the boot, the retry loop, a restore's end) and it resumes from its marker, so an
    # import pauses it between two indexes and starts it again when it ends. Still not cancellable by the operator: the retry loop
    # would start it again, and a Cancel that does not hold would be theatre.
    return register_job(BackgroundJob(
        HEAL_JOB_KIND, HEAL_LABEL, _heal_worker, is_writer=True, cancellable=False, resume_after_import=lambda: start_heal(),
    ))


HEAL_JOB = _heal_job()


def start_heal(engine: Engine | None = None) -> str:
    """:func:`_start_heal`, then (row 567) the retry loop while a window stays open, whatever the answer. Never raises."""
    outcome = _start_heal(engine)
    if outcome != "none":
        ensure_heal_retry()
    return outcome


def _start_heal(engine: Engine | None = None, *, gated: bool = False, stop_seq: int | None = None) -> str:
    """Start the background heal when a marker is open. Returns ``started``, ``running``, ``drain`` (the
    re-index drain runs and rebuilds them at its end), ``none`` (no marker) or ``failed``. Never raises, never builds in the calling thread.

    ``gated`` (the retry loop's start): ``import`` while an import or a committing restore holds the machine, checked again at
    the start, and ``stopped`` when a shutdown asked every job to stop since ``stop_seq``."""
    try:
        if engine is None:
            from src.database import session as _s

            engine = _s.engine
        from sqlalchemy.orm import sessionmaker

        s = sessionmaker(bind=engine, future=True)()
        try:
            if read_state(s) is None:
                return "none"
        finally:
            s.close()
        if HEAL_JOB.status().get("state") == "running":
            return "running"
        from src.jobs.background import get_job

        drain = get_job("reindex-resume")
        if drain is not None and drain.status().get("state") == "running":
            # The drain rebuilds an open window's indexes at its own end (it adopts a marker it finds at its
            # start, and asks the store again at its end): two rebuilds at once would only contend.
            return "drain"
        if not gated:
            from src.jobs.background import StartHeldForRestore

            try:
                HEAL_JOB.start()
            except StartHeldForRestore:
                return "import"  # row 1110: held while an import runs; its end starts the heal again
            return "started"
        # The retry (row 567): the gate is asked again at the start itself, the restore's hold under its own lock.
        if _import_running(unreadable=True):
            return "import"
        from src.jobs.background import StartHeldForRestore, start_unless_restore_held

        try:
            out = start_unless_restore_held(HEAL_JOB, stop_seq=stop_seq)
        except StartHeldForRestore:
            return "import"  # row 1110: held while an import runs; its end starts the heal again
        return "import" if out == "restore" else out
    except Exception as exc:  # noqa: BLE001 - the marker stays; the next start asks again
        log_failure(_LOG, "could not start the keyword index heal", exc, level=logging.WARNING)
        return "failed"


# --- asking again while the process runs (row 567) -------------------------------------------------------------- #
#
# A window can stay open after its drain: the storage guard held writes, the memory or the disk for the sort was short,
# or the rebuild raised (backup_v2's finally, ``finish_window``). Until row 567 the only retry was the next process
# start, so an instance left running for days kept its keyword indexes missing for days, and once the guard released or
# room freed nothing showed it (``owed_waiting_line`` answers None then). This loop asks again every
# ``HEAL_RETRY_S`` while a marker stays open, in a daemon thread of its own, one per process. Each pass is one read of
# the marker and of ``sqlite_master`` plus the same two room readings the heal takes; it starts the heal only when
# nothing else rebuilds, the guard does not hold and the room reads sufficient, and it ends itself once no marker is
# left. It never builds in its own thread: ``start_heal`` starts the task-manager job, which shows its progress.
#
# Lane D's read (2026-11-30): the heal is a writer a restore can neither hold nor stop, so a pass never starts it while an import
# or a committing restore holds the machine, asked again at the start under the restore's own lock; the shutdown ends the loop
# before it stops the jobs, an erased data folder or a marker naming nothing ends it, and the interval is never under a minute.

#: Seconds between two passes. Ten minutes: the rebuild itself takes minutes on a large store, and a pass costs one
#: primary-key read, one schema read and two system readings.
HEAL_RETRY_MIN_S = 60.0


def _retry_interval(raw: str | None) -> float:
    """The env value as seconds: unparsable, not finite or not positive reads as the default 600; anything shorter than
    :data:`HEAL_RETRY_MIN_S` is raised to it (a 0 would spin a core on store reads)."""
    try:
        v = float(raw) if raw not in (None, "") else 600.0
    except (TypeError, ValueError):
        return 600.0
    if not math.isfinite(v) or v <= 0:
        return 600.0
    return max(HEAL_RETRY_MIN_S, v)


HEAL_RETRY_S = _retry_interval(os.environ.get("OO_KEYWORD_INDEX_RETRY_S"))

_RETRY_LOCK = threading.Lock()
#: The loop's own state, read by the drain-status file (``retry_state``): never a figure from another process.
_RETRY: dict = {"running": False, "passes": 0, "last_pass_at": None, "last_outcome": None, "started": 0}
_RETRY_STOP = threading.Event()
_RETRY_THREAD: list[threading.Thread | None] = [None]
#: Set by the shutdown (:func:`stop_heal_retry`) and kept until the next app start (:func:`allow_heal_retry`): a drain whose
#: ``finally`` asks for the loop after the shutdown's stop must not start a new one (lane D's re-read of row 567).
_RETRY_SHUTDOWN: list[bool] = [False]


def retry_state() -> dict:
    """The retry loop's state for the field diagnostics: running, passes, the last pass's time and outcome."""
    with _RETRY_LOCK:
        return {k: _RETRY[k] for k in ("running", "passes", "last_pass_at", "last_outcome", "started")} | {
            "interval_s": HEAL_RETRY_S
        }


#: Outcomes that end the loop: no marker left, the data folder erased (R802: nothing reopens it), a shutdown, or a marker
#: that names nothing to build (a heal could only find it unusable again, every pass).
RETRY_FINAL = ("closed", "erased", "stopped", "unusable")


def retry_once(engine: Engine | None = None, *, stop_seq: int | None = None) -> str:
    """One pass: ``closed`` (no marker), ``erased``, ``stopped`` (a shutdown asked), ``import`` (an import or a restore holds
    the machine), ``unusable`` (the marker names no index), ``rebuilding`` (the heal or the drain runs), ``guard``,
    ``waiting`` (room short), ``unreadable`` (the store could not be read: locked, swapped, failing), or what the gated
    ``_start_heal`` answered. Never raises, never builds."""
    try:
        from src.jobs.background import stop_all_count

        if _RETRY_STOP.is_set() or (stop_seq is not None and stop_all_count() != stop_seq):
            return "stopped"
        from src.paths import data_dir_path, erased_folder_of

        if erased_folder_of(data_dir_path()):
            return "erased"
        if _import_running(unreadable=True):
            return "import"
        if engine is None:
            from src.database import session as _s

            engine = _s.engine
        if engine is None:
            return "unreadable"
        from sqlalchemy.orm import sessionmaker

        s = sessionmaker(bind=engine, future=True)()
        try:
            state = read_state(s)
            if state is None:
                return "closed"
            if not state["planned"]:
                # "unknown" is a read that failed (asked again next pass); a marker read whole that names nothing is unusable,
                # and the heal would only find it so again (heal_bulk_build invents no plan).
                return "unreadable" if state["since"] == "unknown" else "unusable"
            missing = bool([n for n in state["planned"] if n not in _existing_indexes(s.connection())])
            if _running_rebuilder() is not None:
                return "rebuilding"
            if _storage_guard_engaged():
                return "guard"
            if missing:
                room = rebuild_preflight(s, mention_rows_bound(s))
                if room.get("sufficient") is False:
                    note_wait(_room_reason(room))
                    return "waiting"
        finally:
            s.close()
        # Every index present with the marker still open is closed by the heal too (finish_window builds nothing).
        return _start_heal(engine, gated=True, stop_seq=stop_seq)
    except Exception as exc:  # noqa: BLE001 - a pass that fails is asked again at the next one
        log_failure(_LOG, "keyword index retry pass failed", exc, level=logging.INFO)
        return "unreadable"


def _retry_loop() -> None:
    from src.jobs.background import stop_all_count

    seq = stop_all_count()  # a shutdown after this point ends the loop at its next pass, and refuses its start (R689)
    try:
        while not _RETRY_STOP.wait(HEAL_RETRY_S):
            outcome = retry_once(stop_seq=seq)
            with _RETRY_LOCK:
                _RETRY["passes"] += 1
                _RETRY["last_pass_at"] = datetime.now(UTC).isoformat(timespec="seconds")
                _RETRY["last_outcome"] = outcome
            if outcome in RETRY_FINAL:
                return
    finally:
        with _RETRY_LOCK:
            _RETRY["running"] = False


def stop_heal_retry(timeout: float = 2.0) -> bool:
    """For the app's shutdown, BEFORE ``stop_all_jobs`` and the disposal: the loop ends, and a pass already under way is waited
    for up to ``timeout`` so it never reads the store after the engine is disposed. True when no loop thread is left."""
    with _RETRY_LOCK:
        _RETRY_SHUTDOWN[0] = True
    _RETRY_STOP.set()
    t = _RETRY_THREAD[0]
    if t is not None and t.is_alive() and t is not threading.current_thread():
        t.join(max(0.0, timeout))
    return t is None or not t.is_alive()


def allow_heal_retry() -> None:
    """For the app's start: forget an earlier shutdown's latch in this process (the tests' lifespans), so this app may retry."""
    with _RETRY_LOCK:
        _RETRY_SHUTDOWN[0] = False


def ensure_heal_retry() -> bool:
    """Start the retry loop once per process when it is not running. True when this call started it. Never raises.

    The loop reads the marker at each pass and ends when none is left, so starting it without one costs one pass."""
    try:
        with _RETRY_LOCK:
            if _RETRY["running"] or _RETRY_SHUTDOWN[0]:
                return False
            _RETRY["running"] = True
            _RETRY["started"] += 1
        _RETRY_STOP.clear()
        t = threading.Thread(target=_retry_loop, name="keyword-index-retry", daemon=True)
        _RETRY_THREAD[0] = t
        t.start()
        return True
    except Exception as exc:  # noqa: BLE001
        with _RETRY_LOCK:
            _RETRY["running"] = False
        log_failure(_LOG, "could not start the keyword index retry", exc, level=logging.INFO)
        return False
