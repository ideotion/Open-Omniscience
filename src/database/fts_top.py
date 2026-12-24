"""Per-word top lists: the first page of a search for very common words without ranking every match (row 1093, R1049, R1057).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

WHY THIS EXISTS. FTS5 finds the best rows of a ranked search by scoring EVERY row that matches (``ORDER BY bm25() LIMIT``).
Measured at 1M articles (row 1093 design note), that costs about 0.7 us per matching row: a word held by 70% of the library
takes half a second on every search, warm, and the count of the same rows takes 20 ms. Only the order is slow.

WHAT IS KEPT. For a word a search found in many articles, ``article_fts_top`` keeps the ``DEPTH`` articles where that word
alone scores best, with the word's instance count per column and the row's length, and ``article_fts_top_words`` keeps
the statistics the list was built under and its BOUND: the word's own score in the first row left out of the list. Article
numbers, counts and the word itself, inside the library file (encrypted with it); no article text. It is derived: nothing needs it, a missing,
partial or stale list leaves the search on the full ranking (R1057), and :func:`forget_all` empties it whenever the index is
rebuilt.

EXACT BY CONSTRUCTION, NOT BY SAMPLE. A page is answered from the lists only when it can be PROVED to be the page the full
ranking gives; otherwise :func:`page` returns None and the caller ranks every match as before.

- A row's score is FTS5's own sum over the query's words of ``idf * f(count, length)`` (``global_rank.score_rows``, the
  formula row 1089 reproduces bit for bit). Each word's term only grows with that word's count, and every term is >= 0.
- An article at or below the list's WATERMARK (the highest article number when it was built) that is in no list of the query
  and was not rewritten since scores at most the sum of the words' bounds, each scaled to the statistics now: times the IDF
  ratio (the term is linear in it) and by ``max(1, avgdl now / avgdl then)`` (``f`` grows by at most that when the average
  length does, the argument ``global_rank.bound_factor`` makes across files). Its count and length are those the list was
  built from, since the article was not rewritten.
- Rewritten articles are known: triggers on ``articles`` write the number of every article whose text changed, or that was
  inserted at or below the watermark, into ``article_fts_top_changes``; the only other writer of the index text
  (``fts_reindex``) writes there too, and a full rebuild empties the lists. A listed article's length is also read again and
  must equal the one listed. Rewritten articles are scored from their current text (the in-memory index of row 1092).
- Articles above the watermark (added since) are ranked by FTS5 itself, among themselves only (``rowid > watermark``).
- The candidates (every listed article, rewritten ones, the new ones' best) are scored exactly; a candidate missing a word's
  count is read exactly before it can reach the page. The page is returned only when its last score beats the bound by more
  than the rounding margin; the order is FTS5's (score, then article number).

PREFIXES (row 1104). A prefix the index holds ONE word under ranks as that word, so it is answered from the word's list
(part A). A prefix of 2 or 3 characters over several words has a list of its own, kept as ``prefix*`` (part B, chosen
like the words from the index's statistics, :func:`wanted_prefixes`, under its own cap :data:`MAX_PREFIXES` shared between
scripts). Every FTS5 read of such a prefix merges the posting lists of all its words (about 1 s for a two-letter prefix at
1M articles, whatever the LIMIT or rowid range), so a prefix ALONE is answered with no such read: the cap is proved from the
list's record (:func:`_capped_by_list`), the scores use the IDF the list was built under (the order of a one-phrase ranking
does not depend on it), and the new articles are read from their text. With other words it keeps today's path.

So a stale list costs only speed, and the page is the full ranking's page in every case (R1057). A fuzz test against the full
ranking fails when the bound check is switched off (tests/test_fts_top_row1093.py).
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text

_LOG = logging.getLogger(__name__)

WORDS = "article_fts_top_words"
TOP = "article_fts_top"
CHANGES = "article_fts_top_changes"
STATE = "article_fts_top_state"
TABLES = (WORDS, TOP, CHANGES, STATE)
TRIGGERS = ("article_fts_top_au", "article_fts_top_ai", "article_fts_top_ad")
#: Row 1106 (R1064): the lists' rows of one article, found without a scan (the delete trigger below).
ARTICLE_INDEX = "article_fts_top_article"
#: Row 1106: the change log by article, so a delete takes the article's entries with a seek.
CHANGES_INDEX = "article_fts_top_changes_article"

#: Articles kept per word (tuning, row 1093: measured in the PR).
DEPTH = 2000

#: Rewritten articles above which a list is not used until it is built again (each is read from its text).
MAX_CHANGED = 200

#: Candidates read from their text (missing counts) before the page gives up and the full ranking runs.
MAX_READS = int(os.getenv("OO_TOP_READS", "400"))

#: How much the statistics may have moved since a build before the list is built again (the bound loosens with them).
MAX_DRIFT = 1.10

#: New articles above the watermark beyond which the list is built again (they are ranked by FTS5 at each search).
MAX_TAIL_FRACTION = 0.05

#: Words listed at most, shared between the scripts of the library's words by their share of the index (:func:`wanted_terms`);
#: the oldest list built goes first (DEPTH 2,000 at 1M articles: about 47 KB a word, so ~47 MB in all).
MAX_WORDS = 1000

#: Prefix lengths (in characters of the index's own words) that get a list of their own (row 1104 B). A prefix of four or
#: more characters covers few words and few articles in real text (measured: 0.15 s or less at 1M), so it ranks fast as is.
PREFIX_LENGTHS = (2, 3)

#: Prefix lists at most, a cap of their own so they never push a word's list out (row 1104 B, Plan: about 94 MB at 1M). It is
#: shared between the scripts of the library's words by their share of the index (:func:`wanted_prefixes`). Measured: about
#: 40 KB a list at 1M, so about 86 MB at the cap (the Plan's estimate was 94 MB).
MAX_PREFIXES = 2000

#: New articles a one-prefix page reads from their text rather than ranking them with FTS5 (row 1104 B: every FTS5 read of a
#: prefix merges the posting lists of all its words, about 1 s for a two-letter prefix at 1M, so the page makes none).
MAX_TAIL_READS = 500

#: The bound must be beaten by this relative margin: rounding (fused multiply-add, R1047's TIE) can never decide a page.
MARGIN = 1e-9


def is_prefix(term: str) -> bool:
    """A prefix list is kept under its prefix and a ``*`` (``th*``): the tokenizer never puts ``*`` inside a word."""
    return term.endswith("*")


def match_of(term: str) -> str:
    """The MATCH of a listed term alone: the word as a phrase, or the prefix as a prefix phrase (``"th"*``)."""
    if is_prefix(term):
        return '"' + term[:-1].replace('"', '""') + '"*'
    return '"' + term.replace('"', '""') + '"'


def min_articles() -> int:
    """A word gets a list once a search finds it in at least this many articles (OO_SEARCH_TOP_MIN, default 100,000)."""
    try:
        return max(1, int(os.getenv("OO_SEARCH_TOP_MIN", "100000")))
    except (TypeError, ValueError):
        return 100_000


def enabled() -> bool:
    """OO_SEARCH_TOP=0 turns the lists off (every search ranks every match, as before row 1093)."""
    return os.getenv("OO_SEARCH_TOP", "1") != "0"


_DDL = (
    f"CREATE TABLE IF NOT EXISTS {WORDS} (term TEXT PRIMARY KEY, wt REAL NOT NULL, wb REAL NOT NULL, rows INTEGER NOT NULL,"
    " tokens INTEGER NOT NULL, hits INTEGER NOT NULL, watermark INTEGER NOT NULL, change_seq INTEGER NOT NULL,"
    " bound REAL NOT NULL, depth INTEGER NOT NULL, n INTEGER NOT NULL)",
    f"CREATE TABLE IF NOT EXISTS {TOP} (term TEXT NOT NULL, article_id INTEGER NOT NULL, title_n INTEGER NOT NULL,"
    " body_n INTEGER NOT NULL, len INTEGER NOT NULL, PRIMARY KEY (term, article_id)) WITHOUT ROWID",
    # AUTOINCREMENT: a number is never given out twice, even after the log was emptied (a list reads ``seq >`` its own mark).
    f"CREATE TABLE IF NOT EXISTS {CHANGES} (seq INTEGER PRIMARY KEY AUTOINCREMENT, article_id INTEGER NOT NULL)",
    # ``gen`` moves at every full rebuild of the index (a build read before it is never written after it); ``tok`` is the
    # index's tokenizer option the lists were built under.
    f"CREATE TABLE IF NOT EXISTS {STATE} (k INTEGER PRIMARY KEY CHECK (k = 1), watermark INTEGER NOT NULL,"
    " gen INTEGER NOT NULL DEFAULT 0, tok TEXT)",
    # Every rewrite of an article's indexed text, and an insert that reuses a number at or below the watermark (SQLite reuses
    # the highest free rowid after the last rows were deleted), is written down: those rows are scored from their text.
    f"CREATE TRIGGER IF NOT EXISTS article_fts_top_au AFTER UPDATE OF id, title, content ON articles BEGIN"  # nosec B608 # module constants only
    f" INSERT INTO {CHANGES}(article_id) VALUES (old.id); INSERT INTO {CHANGES}(article_id) VALUES (new.id); END",
    f"CREATE TRIGGER IF NOT EXISTS article_fts_top_ai AFTER INSERT ON articles"  # nosec B608 # module constants only
    f" WHEN new.id <= (SELECT watermark FROM {STATE} WHERE k = 1) BEGIN"
    f" INSERT INTO {CHANGES}(article_id) VALUES (new.id); END",
)

#: Row 1106 (R1064): an article's rows leave the lists IN THE SAME TRANSACTION as the article (a source delete, a cascade, any
#: DELETE on ``articles``), so no list keeps a trace of it (its number, a word it held, its counts), and its entries leave the
#: change log too (a number reused later at or below the watermark is logged again by ``article_fts_top_ai``). The list's row
#: count (``n``) goes down with it, so its page still reads as built (a deleted row is one fewer candidate; the bound on the rows
#: not listed is unchanged). A log of deletes for the builder to purge later was refused (R1064): the log would itself be a trace.
#: Left until the list's next build: its corpus totals (rows, tokens, hits), its bound and its watermark, which were taken
#: with the article still there (aggregate numbers, none of them the article's own words or counts).
_DELETE_DDL = (
    f"CREATE INDEX IF NOT EXISTS {ARTICLE_INDEX} ON {TOP}(article_id)",
    f"CREATE INDEX IF NOT EXISTS {CHANGES_INDEX} ON {CHANGES}(article_id)",
    f"CREATE TRIGGER IF NOT EXISTS article_fts_top_ad AFTER DELETE ON articles BEGIN"  # nosec B608 # module constants only
    f" UPDATE {WORDS} SET n = n - (SELECT count(*) FROM {TOP} t WHERE t.term = {WORDS}.term AND t.article_id = old.id)"
    f" WHERE term IN (SELECT term FROM {TOP} WHERE article_id = old.id);"
    f" DELETE FROM {TOP} WHERE article_id = old.id;"
    f" DELETE FROM {CHANGES} WHERE article_id = old.id; END",
)



def list_ddl() -> tuple[str, ...]:
    """Every statement the lists are made with, in order (row 1105 A: a library part is made with exactly these when it gets
    lists, and the part's schema check accepts them, present all together or not at all)."""
    return _DDL + _DELETE_DDL

#: The columns each table must have; tables of another layout (an unreleased build's) are dropped and made again by
#: :func:`ensure`, and until then no page is answered from them. They hold nothing that cannot be built again.
_COLUMNS = {
    WORDS: ("term", "wt", "wb", "rows", "tokens", "hits", "watermark", "change_seq", "bound", "depth", "n"),
    TOP: ("term", "article_id", "title_n", "body_n", "len"),
    CHANGES: ("seq", "article_id"),
    STATE: ("k", "watermark", "gen", "tok"),
}


def _tables(session: Any) -> int:
    """4 when every table is there with its layout, 0 when none is, -1 for anything else (a partial or other layout)."""
    have = {str(r[0]) for r in session.execute(text(
        f"SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('{WORDS}', '{TOP}', '{CHANGES}', '{STATE}')"))}  # noqa: S608  # nosec B608 # module constants
    if not have:
        return 0
    if len(have) != 4:
        return -1
    for t, cols in _COLUMNS.items():
        if tuple(str(r[1]) for r in session.execute(text(f"PRAGMA table_info({t})"))) != cols:
            return -1
    return 4


def _has_tables(session: Any) -> bool:
    return _tables(session) == 4


def ensure(session: Any) -> None:
    """Create the tables and triggers where missing (only when a list is first built; the caller holds the writer gate). Tables
    of another layout are dropped first."""
    if _tables(session) == -1:
        for name in TRIGGERS:
            session.execute(text(f"DROP TRIGGER IF EXISTS {name}"))
        for t in _COLUMNS:
            session.execute(text(f"DROP TABLE IF EXISTS {t}"))
    for ddl in _DDL:
        session.execute(text(ddl))
    # Through the heal, never the bare DDL: lists made before the delete trigger get their leftovers purged before it exists
    # (the heal's "nothing to do" test is that the trigger and its indexes are there).
    heal_delete_trigger(session)


def heal_delete_trigger(conn: Any) -> int:
    """Row 1106 (R1064), on every open (``fts.ensure_fts``, the unlock): a library whose lists were made before the delete
    trigger gets it now, with its indexes, and every row an already deleted article left behind is purged first, all in the
    caller's transaction, so no erase or delete report after this open can find one. When there is nothing to do: one
    ``sqlite_master`` read when the trigger is there; with no lists, two reads and a no-op ``DROP ... IF EXISTS`` per list
    object. Otherwise, once, the indexes are built and each
    listed article checked (bounded by the caps: at most (MAX_WORDS + MAX_PREFIXES) x DEPTH rows; measured, all statements,
    6M list rows over 1M articles, 132k to purge: 5.7 s unencrypted, 16.9 s SQLCipher, 4 cores).
    Returns the number of rows purged, including rows of live articles rewritten since their list was built (they are read
    from their text anyway); -1: nothing to do."""
    have = {(str(r[0]), str(r[1])) for r in conn.execute(text(
        "SELECT type, name FROM sqlite_master WHERE (type = 'trigger' AND name = :g) OR (type = 'index' AND name IN (:x, :c))"),
        {"g": "article_fts_top_ad", "x": ARTICLE_INDEX, "c": CHANGES_INDEX})}
    if {("trigger", "article_fts_top_ad"), ("index", ARTICLE_INDEX), ("index", CHANGES_INDEX)} <= have:
        return -1
    if _tables(conn) != 4:
        # No lists yet (their first build makes the trigger with them), or a partial set or tables of another layout: a
        # trigger naming columns they lack would make every article delete fail, and such tables answer no page but may
        # hold rows of deleted articles, so they go whole now (derived; the next build makes them again). A list trigger
        # left with no tables (an older build dropped them but knew only its own triggers) goes too. At unlock, before
        # the idle builder starts.
        drop_all(conn)
        return -1
    conn.execute(text(_DELETE_DDL[0]))
    conn.execute(text(_DELETE_DDL[1]))
    # Through the new index: each listed article checked once (a NOT IN over every row was 5x slower).
    gone = conn.execute(text(
        f"DELETE FROM {TOP} WHERE article_id IN (SELECT DISTINCT t.article_id FROM {TOP} t"  # noqa: S608  # nosec B608 # a module constant
        " WHERE NOT EXISTS (SELECT 1 FROM articles a WHERE a.id = t.article_id))")).rowcount or 0
    # A deleted article whose number was given again before the trigger existed: its old rows sit under a live number. Its
    # reinsert was logged (``article_fts_top_ai``) after the list was built, and a list's own log entries are pruned only once
    # every list is past them, so the rows of any article logged since its list's build go (pages read such rows from their
    # text anyway). Driven from the log, which is small: a seek per logged article, never a pass over every list row (second
    # reads: the EXISTS alone scanned all 6M rows, 7-11 s).
    gone += conn.execute(text(
        f"DELETE FROM {TOP} WHERE article_id IN (SELECT article_id FROM {CHANGES})"  # noqa: S608  # nosec B608 # module constants
        f" AND EXISTS (SELECT 1 FROM {CHANGES} c JOIN {WORDS} w ON w.term = {TOP}.term"
        f" WHERE c.article_id = {TOP}.article_id AND c.seq > w.change_seq)")).rowcount or 0
    conn.execute(text(
        f"DELETE FROM {CHANGES} WHERE NOT EXISTS (SELECT 1 FROM articles a WHERE a.id = {CHANGES}.article_id)"))  # noqa: S608  # nosec B608 # a module constant
    if gone:
        conn.execute(text(f"UPDATE {WORDS} SET n = (SELECT count(*) FROM {TOP} t WHERE t.term = {WORDS}.term)"))  # noqa: S608  # nosec B608 # module constants
    conn.execute(text(_DELETE_DDL[2]))
    return int(gone)


def drop_all(con: Any) -> None:
    """Drop every list table and trigger (indexes go with their tables). The lists are derived: the next build makes them."""
    from src.database.fts import _run

    def run(sql: str) -> None:
        if hasattr(con, "exec_driver_sql") or not hasattr(con, "get_bind"):
            _run(con, sql)  # a SQLAlchemy Connection or a DB-API connection
        else:
            con.execute(text(sql))  # an ORM Session (``ensure``)

    for name in TRIGGERS:
        run(f"DROP TRIGGER IF EXISTS main.{name}")
    for t in _COLUMNS:
        run(f"DROP TABLE IF EXISTS main.{t}")


def _db_errors() -> tuple[type[BaseException], ...]:
    """What a failed statement raises here: SQLAlchemy wraps only the dialect's own driver (stdlib ``sqlite3``), so on an
    encrypted library sqlcipher3's errors arrive bare, and they share no base class with the stdlib's."""
    import sqlite3

    from sqlalchemy.exc import DBAPIError

    out: tuple[type[BaseException], ...] = (sqlite3.DatabaseError, DBAPIError, OSError)
    try:
        # The exception class only (no open: tests/test_import_scoped_file_check.py).
        from sqlcipher3.dbapi2 import DatabaseError as SqlcipherDatabaseError
    except ImportError:
        return out
    return (*out, SqlcipherDatabaseError)


def heal_or_drop(conn: Any) -> int:
    """:func:`heal_delete_trigger` for the unlock (``fts.ensure_fts``): a heal that fails with a database error (a full
    disk, an I/O error) must not keep the library shut, and must not leave lists with leftovers and no trigger either. It runs under a savepoint;
    on a database error the lists are dropped instead, as one unit (derived, rebuilt when idle), so no row of a deleted
    article stays either way. When SQLite has already rolled the whole transaction back there is no savepoint to return to:
    the lists are still dropped, then the error is raised (the caller's earlier work in that transaction is gone too, and
    the next open finds nothing left to heal). The drop's own failure is raised. Returns as the heal does; -2 when the lists
    were dropped."""
    from src.database.fts import _back_to_savepoint, _run

    _run(conn, "SAVEPOINT oo_top_heal")
    try:
        n = heal_delete_trigger(conn)
    except _db_errors() as e:
        kept = _back_to_savepoint(conn, "oo_top_heal")
        _LOG.warning("search top lists: heal failed (%s%s); dropping the lists, rebuilt when idle", type(e).__name__,
                     "" if kept else ", transaction lost")
        _run(conn, "SAVEPOINT oo_top_drop")
        try:
            drop_all(conn)
        except BaseException:
            _back_to_savepoint(conn, "oo_top_drop")  # all or nothing: never the triggers gone and the tables left
            raise
        _run(conn, "RELEASE oo_top_drop")
        if not kept:
            raise
        return -2
    except BaseException:
        _back_to_savepoint(conn, "oo_top_heal")
        raise
    _run(conn, "RELEASE oo_top_heal")
    return n


def forget_all(con: Any) -> None:
    """Empty every list (a full rebuild of the index): ``con`` is a DB-API or SQLAlchemy connection in the caller's transaction."""
    from src.database.fts import _run

    have = {str(r[0]) for r in _run(con, "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()} & set(_COLUMNS)
    if have and (have != set(_COLUMNS) or any(
            tuple(str(r[1]) for r in _run(con, f"PRAGMA table_info({t})").fetchall()) != cols for t, cols in _COLUMNS.items())):
        # Another layout (an unreleased build's): dropped with the triggers that write them (left alone, a trigger naming a
        # dropped table fails every article insert and update), made again by the next build.
        for name in TRIGGERS:
            _run(con, f"DROP TRIGGER IF EXISTS {name}")
        for t in _COLUMNS:
            _run(con, f"DROP TABLE IF EXISTS {t}")
        return
    for t in (TOP, WORDS, CHANGES):
        if t in have:
            _run(con, f"DELETE FROM {t}")  # nosec B608 # module constants
    if STATE in have:  # kept, with its generation moved on: a build that read the old index is refused at its write
        _run(con, f"UPDATE {STATE} SET watermark = 0, gen = gen + 1, tok = NULL")  # nosec B608 # a module constant


def note_rewritten(con: Any, ids: Sequence[int]) -> None:
    """The index text of ``ids`` was written outside the ``articles`` triggers (``fts_reindex``): their lists' rows are stale."""
    from src.database.fts import _run

    if not ids:
        return
    have = _run(con, f"SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = '{CHANGES}'").fetchone()  # nosec B608 # a module constant
    if have:
        _run(con, f"INSERT INTO {CHANGES}(article_id) VALUES (?)", [(int(i),) for i in ids])  # nosec B608 # a module constant


# --------------------------------------------------------------------------- #
# Which queries the lists can answer
# --------------------------------------------------------------------------- #

def _term_of(session: Any, phrase_match: str) -> tuple[str, str | None] | None:
    """``(term, prefix)``: the one index term a phrase's MATCH is, and the tokenized prefix when the phrase is a prefix
    (``harb*``) that the index's vocabulary holds exactly one word under (row 1104: FTS5 then ranks it exactly as that word).
    None for a column filter, ``^``, several words, or a prefix over no word or several. Nothing of the query is kept."""
    from src.database import global_rank as gr

    col, first, body, prefix = gr._phrase_parts(phrase_match)
    if col is not None or first or not body or any(ch.isspace() for ch in body):
        return None
    sc = gr._Scratch(gr._tokenizer_of(gr._SessionReads(session)))
    try:
        toks = sc.tokens(body)
    finally:
        sc.close()
    if len(toks) != 1:
        return None
    if not prefix:
        return toks[0], None
    under = _words_under(session, toks[0])
    if len(under) == 1:
        return under[0], toks[0]
    if len(under) > 1 and len(toks[0]) in PREFIX_LENGTHS and _listed(session, toks[0] + "*"):
        return toks[0] + "*", None  # row 1104 B: the prefix's own list, when it has one (the page says no_list otherwise)
    return None


def _listed(session: Any, term: str) -> bool:
    """``term`` has a list (one primary-key read): a prefix with none keeps today's path at no cost (security read B, row 1104
    B: a plan for it would first count the prefix, about 1 s at 1M, and then fall back anyway)."""
    if not _has_tables(session):
        return False
    return session.execute(text(f"SELECT 1 FROM {WORDS} WHERE term = :t"), {"t": term}).first() is not None  # noqa: S608  # nosec B608 # a module constant


_PREFIX_VOCAB = "temp.oo_fts_top_prefix_vocab"


def _counted(plan: Any, p: Any) -> str:
    """The MATCH whose articles are counted for phrase ``p``: a prefix standing for its one word counts that word (the same
    articles, read from one posting list instead of a prefix scan; the page checked the vocabulary inside its bracket)."""
    if p.index in plan.prefixes:
        return '"' + plan.terms[p.index].replace('"', '""') + '"'
    return str(p.match)


def _only_word_under(session: Any, prefix: str) -> str | None:
    """The one index word that starts with ``prefix``, or None (none, or two or more)."""
    under = _words_under(session, prefix)
    return under[0] if len(under) == 1 else None


def _words_under(session: Any, prefix: str) -> list[str]:
    """The first two index words that start with ``prefix`` (fewer when there are fewer). One range read of the index's own
    vocabulary through a temp ``fts5vocab`` (it holds no data). It is made once per connection and kept: on the connection
    directly (no writer gate), and only when missing, so a search makes no schema change on a connection that has it."""
    con = session.connection()
    have = session.execute(text("SELECT 1 FROM temp.sqlite_master WHERE name = :n"), {"n": _PREFIX_VOCAB.split(".", 1)[1]}).first()
    if have is None:
        con.exec_driver_sql(f"CREATE VIRTUAL TABLE IF NOT EXISTS {_PREFIX_VOCAB} USING fts5vocab(main, article_fts, row)")
    # The words starting with the prefix are one run from it in binary order, so the second row says whether there is a second
    # word (no upper bound: prefix + U+10FFFF would miss a word holding that character next).
    rows = [str(r[0]) for r in session.execute(
        text(f"SELECT term FROM {_PREFIX_VOCAB} WHERE term >= :p ORDER BY term LIMIT 2"),  # noqa: S608  # nosec B608 # a module constant
        {"p": prefix},
    )]
    return [t for t in rows if t.startswith(prefix)]


def _plain(tree: Any) -> bool:
    """Words joined by AND and OR only (a NOT, NEAR or anything else keeps today's path, Plan's ruling (4))."""
    if tree.kind == "phrase":
        return True
    if tree.kind in ("and", "or"):
        return all(_plain(c) for c in tree.children)
    return False


@dataclass
class Plan:
    """A query the lists may answer: its tree, phrases and each phrase's index term."""

    match: str
    tree: Any
    phrases: list
    terms: dict[int, str]
    #: phrase index -> its tokenized prefix, for a prefix phrase standing for its one word (checked again inside the page)
    prefixes: dict[int, str] = field(default_factory=dict)


def plan_of(session: Any, match: str) -> Plan | None:
    from src.database import global_rank as gr

    try:
        tree, phrases = gr.phrases_of(match)
    except (gr.NotCovered, ValueError):
        return None
    if not phrases or not _plain(tree):
        return None
    terms: dict[int, str] = {}
    prefixes: dict[int, str] = {}
    for p in phrases:
        t = _term_of(session, p.match)
        if t is None:
            return None
        terms[p.index] = t[0]
        if t[1] is not None:
            prefixes[p.index] = t[1]
    if len(phrases) > 1 and any(is_prefix(t) for t in terms.values()):
        # Row 1104 B: a prefix over several words is answered from its list only alone. With other words the page must count
        # the prefix's articles and rank the new ones with FTS5, and each such read merges every word's posting list: slower
        # than today's one ranked read (measured at 1M: t5* harbour 12.7 s against 8.9 s).
        return None
    return Plan(match, tree, list(phrases), terms, prefixes)


# --------------------------------------------------------------------------- #
# Building one word's list
# --------------------------------------------------------------------------- #


def build_term(session: Any, term: str, *, depth: int | None = None, weights: tuple[float, float] | None = None,
               min_hits: int = 0, stop: threading.Event | None = None) -> bool:
    """Build (or build again) ``term``'s list from one ranked read of the word alone; True when written.

    The reads describe one state of the index: the index's totals key (which any write to it moves) is the same before and
    after them, so no rewrite, insert or delete came between. The write follows under the writer gate and is refused when the
    index was rebuilt (``gen``), its tokenizer changed, or the library file was swapped (``library_generation``) since the
    reads; writes that came after the reads are what the lists already allow for (new rows above the watermark, rewrites
    logged after the change mark, deletes). A row whose counts do not give back FTS5's own score to 1e-12 is never listed (the
    list is not written at all)."""
    from src.database import fts
    from src.database import global_rank as gr
    from src.database.writer import connection_first, write_lock

    depth = DEPTH if depth is None else int(depth)
    wt, wb = weights if weights is not None else fts._bm25_weights()
    reads = gr._SessionReads(session)
    q = match_of(term)
    from src.database import library_generation

    session.rollback()
    lib_gen = library_generation.current()
    if stop is not None and stop.is_set():
        return False
    reading = None
    try:
        if stop is not None:  # a stop interrupts the reads (a quit never leaves a long read running into the shutdown)
            reading = (stop, session.connection().connection.dbapi_connection)
            with _READING_LOCK:
                _READING.append(reading)
            if stop.is_set():
                return False
        totals = gr.file_totals(reads)
        if totals is None:
            return False
        have = _has_tables(session)
        gen = _state(session)[0] if have else None
        tok = gr._tokenizer_of(reads)
        change_seq = int(session.execute(text(f"SELECT coalesce(max(seq), 0) FROM {CHANGES}")).scalar() or 0) if have else 0  # noqa: S608  # nosec B608 # a module constant
        watermark = int(session.execute(text("SELECT coalesce(max(id), 0) FROM article_fts_docsize")).scalar() or 0)
        if stop is not None and stop.is_set():  # an interrupt between statements is lost: looked at before each long read
            return False
        hits = int(session.execute(text("SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q)"), {"q": q}).scalar() or 0)
        if hits < min_hits:
            return False  # ranked fast without a list
        if stop is not None and stop.is_set():
            return False
        rows = session.execute(
            text("SELECT rowid, bm25(article_fts, :wt, :wb), bm25(article_fts, 1.0, 0.0), bm25(article_fts, 0.0, 1.0)"
                 " FROM article_fts WHERE article_fts MATCH :q ORDER BY bm25(article_fts, :wt, :wb), rowid LIMIT :n"),
            {"q": q, "wt": wt, "wb": wb, "n": depth + 1},
        ).fetchall()
        ids = [int(r[0]) for r in rows]
        lengths: dict[int, int] = {}
        for at in range(0, len(ids), gr._CHUNK):
            for rid, sz in session.execute(
                text("SELECT id, sz FROM article_fts_docsize WHERE id IN (SELECT value FROM json_each(:ids))"),
                {"ids": gr._ids_json(ids[at : at + gr._CHUNK])},
            ):
                lengths[int(rid)] = gr._row_length(sz)
        after = gr.file_totals(reads)
    finally:
        if reading is not None:
            with _READING_LOCK:
                _READING.remove(reading)
        session.rollback()
    if after is None or after.key != totals.key or not rows:
        return False
    got = _entries(rows, lengths, totals, hits, (wt, wb), depth)
    if got is None:
        return False
    entries, bound = got
    connection_first(session)
    with write_lock():
        ensure(session)
        now_gen = _state(session)[0]
        # With no lists yet there is no generation to compare (a rebuild before the first list leaves none): the index must
        # then be exactly as read.
        # The index must still be exactly as read: an insert between the reads and this gate could reuse the number at this
        # build's watermark, which the insert trigger does not log until the watermark below is written.
        now_totals = gr.file_totals(reads)
        if (stop is not None and stop.is_set()) or now_totals is None or now_totals.key != totals.key:
            session.rollback()
            return False
        if (library_generation.current() != lib_gen or (gen is not None and now_gen != gen)
                or gr._tokenizer_of(reads) != tok):
            session.rollback()
            return False  # the index was rebuilt, re-tokenized or swapped since the reads
        session.execute(text(f"DELETE FROM {TOP} WHERE term = :t"), {"t": term})  # noqa: S608  # nosec B608 # a module constant
        session.execute(
            text(f"INSERT INTO {TOP}(term, article_id, title_n, body_n, len) VALUES (:t, :i, :tn, :bn, :d)"),  # noqa: S608  # nosec B608 # a module constant
            [{"t": term, "i": i, "tn": tn, "bn": bn, "d": d} for i, tn, bn, d in entries],
        )
        session.execute(
            text(f"INSERT OR REPLACE INTO {WORDS}(term, wt, wb, rows, tokens, hits, watermark, change_seq, bound, depth, n)"  # noqa: S608  # nosec B608 # a module constant
                 " VALUES (:t, :wt, :wb, :r, :tok, :h, :w, :c, :b, :dep, :n)"),
            {"t": term, "wt": wt, "wb": wb, "r": totals.rows, "tok": totals.tokens, "h": hits, "w": watermark,
             "c": change_seq, "b": bound, "dep": depth, "n": len(entries)},
        )
        session.execute(
            text(f"INSERT INTO {STATE}(k, watermark, tok) VALUES (1, :w, :tk) ON CONFLICT(k) DO UPDATE SET"  # noqa: S608  # nosec B608 # a module constant
                 " watermark = max(watermark, :w), tok = :tk"),
            {"w": watermark, "tk": tok},
        )
        # The oldest lists go past MAX_WORDS, and the oldest prefix lists past MAX_PREFIXES, each cap counting its own kind
        # (INSERT OR REPLACE gives a rebuilt word a new rowid, so rowid order is build order).
        for kind, cap in (("<>", MAX_WORDS), ("=", MAX_PREFIXES)):
            over = (f"SELECT term FROM {WORDS} WHERE substr(term, -1) {kind} '*' ORDER BY rowid DESC LIMIT -1 OFFSET :m")  # nosec B608 # module constants
            session.execute(text(f"DELETE FROM {TOP} WHERE term IN ({over})"), {"m": cap})  # noqa: S608  # nosec B608 # module constants
            session.execute(text(f"DELETE FROM {WORDS} WHERE term IN ({over})"), {"m": cap})  # noqa: S608  # nosec B608 # module constants
        _prune_changes(session)
        session.commit()
    return True


def _entries(rows: Sequence[Any], lengths: dict[int, int], totals: Any, hits: int, weights: tuple[float, float],
             depth: int) -> tuple[list[tuple[int, int, int, int]], float] | None:
    """A list's rows ``(article, title count, body count, length)`` and its BOUND, from one ranked read of the word alone
    (``rowid``, its bm25 and its two one-column scores, best first, ``depth + 1`` rows at most) and the rows' lengths; None
    when a row's counts do not give back FTS5's own score to 1e-12 (the list is then never written)."""
    from src.database import global_rank as gr

    avgdl = totals.tokens / totals.rows
    local_idf = gr.idf(totals.rows, hits)
    entries: list[tuple[int, int, int, int]] = []
    for rid, s, s_title, s_body in rows[:depth]:
        d = lengths.get(int(rid))
        if d is None:
            return None
        try:
            t_n = gr._count_from(float(s_title), local_idf, float(d), avgdl)
            b_n = gr._count_from(float(s_body), local_idf, float(d), avgdl)
            a = gr._freq(t_n, b_n, weights)
        except ArithmeticError:
            return None
        mine = -1.0 * (local_idf * ((a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * d / avgdl))))
        if abs(mine - float(s)) > 1e-12 * max(1e-12, abs(float(s))):
            return None  # the counts do not give back FTS5's score: never listed
        entries.append((int(rid), t_n, b_n, d))
    return entries, (-float(rows[depth][1]) if len(rows) > depth else 0.0)


#: The connections a build is reading on, with the stop that interrupts them (:meth:`Builder.stop`).
_READING_LOCK = threading.Lock()
_READING: list[tuple[threading.Event, Any]] = []


def _interrupt_locked(stop: threading.Event) -> None:
    """Interrupt the reading connections of the build that ``stop`` stops (``_READING_LOCK`` held, so each is still the build's)."""
    for raw in [raw for ev, raw in _READING if ev is stop]:
        try:
            raw.interrupt()
        except Exception:  # noqa: BLE001 - best effort: the build stops at its write anyway  # nosec B110
            continue


def _state(session: Any) -> tuple[int, str | None]:
    """``(gen, tok)`` of the state row (``(0, None)`` before any build)."""
    row = session.execute(text(f"SELECT gen, tok FROM {STATE} WHERE k = 1")).fetchone()  # noqa: S608  # nosec B608 # a module constant
    return (int(row[0]), row[1]) if row else (0, None)


def _prune_changes(session: Any) -> None:
    """Changes older than every list's build are read by no list any more (all of them when no list is left). Writer gate held."""
    session.execute(text(f"DELETE FROM {CHANGES} WHERE seq <= (SELECT coalesce(min(change_seq), 9223372036854775807) FROM {WORDS})"))  # noqa: S608  # nosec B608 # module constants


# --------------------------------------------------------------------------- #
# Answering a page
# --------------------------------------------------------------------------- #


@dataclass
class Outcome:
    """Why a search took the lists or not (counted for the PR's hit rate; no query text is kept)."""

    used: bool
    reason: str
    stale_terms: tuple[str, ...] = ()


_STATS_LOCK = threading.Lock()
STATS: dict[str, int] = {}


def _count(reason: str) -> None:
    with _STATS_LOCK:
        STATS[reason] = STATS.get(reason, 0) + 1


def page(session: Any, plan: Plan, k: int, *, gate: str, weights: tuple[float, float] | None = None,
         check_bound: bool = True, outcome: list | None = None) -> list[int] | None:
    """The first ``k`` ids of the full ranking of ``plan.match`` (FTS5's order: score, then article number) among the
    articles ``gate`` keeps, or None when that cannot be proved from the lists (the caller ranks every match).

    ``gate`` is the ranked query's own gate fragment (``fts._user_gate()``), written for ``article_fts.rowid``."""
    from src.database import fts
    from src.database import global_rank as gr

    def no(reason: str, stale: Sequence[str] = ()) -> list[int] | None:
        _count(reason)
        if outcome is not None:
            outcome.append(Outcome(False, reason, tuple(stale)))
        return None

    if k <= 0:
        return no("empty")
    if not _has_tables(session):
        return no("no_lists")
    from src.database.maintenance import other_connection_watch

    watch = other_connection_watch(session)  # the request's deadline, asked between Python steps too (row 1270)
    go_on = None if watch is None else (lambda: gr._watched(watch))
    wt, wb = weights if weights is not None else fts._bm25_weights()
    reads = gr._SessionReads(session)
    totals = gr.file_totals(reads)
    if totals is None:
        return no("empty_index")
    # A prefix stands for its one word only while the index holds no other word under it: read again after the totals key,
    # which the page compares at its end, so a word added under the prefix since the plan refuses the page.
    if any(_only_word_under(session, pre) != plan.terms[pi] for pi, pre in plan.prefixes.items()):
        return no("prefix_moved")
    # The lists' three triggers, and the index's own three (security read A, row 1104 B: a row is read from its text only while
    # the index follows that text; row 1106: without the delete trigger deletes would leave rows again).
    have_triggers = int(session.execute(text(
        "SELECT count(*) FROM sqlite_master WHERE type = 'trigger' AND name IN ('article_fts_top_au', 'article_fts_top_ai',"
        " 'article_fts_top_ad', 'article_fts_ai', 'article_fts_ad', 'article_fts_au')"
    )).scalar() or 0)
    gen, tok = _state(session)
    if have_triggers != 6 or tok != gr._tokenizer_of(reads):
        return no("unwatched")  # without the triggers a rewrite would go unseen; another tokenizer, other terms
    terms = sorted(set(plan.terms.values()))
    meta = {
        str(r[0]): r for r in session.execute(
            text(f"SELECT term, wt, wb, rows, tokens, hits, watermark, change_seq, bound, depth, n, rowid FROM {WORDS}"  # noqa: S608  # nosec B608 # a module constant
                 " WHERE term IN (SELECT value FROM json_each(:t))"),
            {"t": _json(terms)},
        )
    }
    missing = [t for t in terms if t not in meta]
    if missing:
        return no("no_list", missing)
    if any(float(meta[t][1]) != wt or float(meta[t][2]) != wb for t in terms):
        return no("weights", terms)
    if any(int(meta[t][9]) < k for t in terms):
        return no("deeper_than_list")
    if any(not 0 <= int(meta[t][10]) <= int(meta[t][9]) + 1 or int(meta[t][9]) > DEPTH for t in terms):
        return no("bad_list", terms)  # row 1270: deeper, or holding more rows, than a build writes
    avgdl = totals.tokens / totals.rows
    watermark = min(int(meta[t][6]) for t in terms)
    # ONE PREFIX ALONE (row 1104 B): no FTS5 read of the prefix at all, since each one merges every word's posting list (the
    # cost the list exists to avoid). The order of a one-phrase ranking does not depend on the phrase's IDF (every score is
    # that one positive IDF times a term of the row's own counts and length), so the scores here use the IDF the list was
    # built under, the bound included; and the new articles above the watermark (at most MAX_TAIL_READS) are scored from
    # their text with the same IDF instead of being ranked by FTS5. Any other query counts its phrases as before.
    tail_ids: list[int] = []
    alone = len(plan.phrases) == 1 and plan.tree.kind == "phrase" and is_prefix(plan.terms[plan.phrases[0].index])
    if alone:
        tail_ids = [int(r[0]) for r in session.execute(
            text("SELECT id FROM article_fts_docsize WHERE id > :w ORDER BY id LIMIT :n"), {"w": watermark, "n": MAX_TAIL_READS + 1})]
        if len(tail_ids) > MAX_TAIL_READS:
            # Too many new rows to read from text, and the counting path would merge the prefix's posting lists twice
            # (slower than no list): the full ranking answers until the list is built again (Opus read, row 1104 B).
            return no("stale", terms)
    if alone:
        _count("one_prefix")
        m0 = meta[plan.terms[plan.phrases[0].index]]
        hits = {plan.phrases[0].index: int(m0[5])}
        idf_now = {plan.phrases[0].index: gr.idf(int(m0[3]), int(m0[5]))}
    else:
        tail_ids = []
        # Counted here, never kept: nothing of the query outlives the search (R1021).
        hits = {p.index: int(session.execute(text("SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q)"),
                                              {"q": _counted(plan, p)}).scalar() or 0) for p in plan.phrases}
        idf_now = {p.index: gr.idf(totals.rows, hits[p.index]) for p in plan.phrases}
    stale = []
    bound_of: dict[int, float] = {}
    for p in plan.phrases:
        m = meta[plan.terms[p.index]]
        then_avgdl = float(m[4]) / float(m[3])
        idf_then = gr.idf(int(m[3]), int(m[5]))
        grow = _length_growth(avgdl, then_avgdl)
        ratio = idf_now[p.index] / idf_then
        if grow > MAX_DRIFT or ratio > MAX_DRIFT:
            stale.append(plan.terms[p.index])
        bound_of[p.index] = float(m[8]) * grow * ratio
    if totals.rows and (int(session.execute(text("SELECT count(*) FROM article_fts_docsize WHERE id > :w"), {"w": watermark}).scalar() or 0)
                        > MAX_TAIL_FRACTION * totals.rows):
        stale.extend(terms)
    since = min(int(meta[t][7]) for t in terms)
    changed = {int(r[0]) for r in session.execute(
        text(f"SELECT DISTINCT article_id FROM {CHANGES} WHERE seq > :s LIMIT :n"), {"s": since, "n": MAX_CHANGED + 1}  # noqa: S608  # nosec B608 # a module constant
    )}
    if len(changed) > MAX_CHANGED:
        return no("stale", terms)  # too many rows to read from their text: built again first
    # A drifted list (statistics or new articles past the limits) still answers exactly, more slowly: it is built again.
    stale = sorted(set(stale))
    # Listed counts per phrase; a listed row rewritten since is read again from its text below.
    counts: dict[int, dict[int, tuple[int, int]]] = {p.index: {} for p in plan.phrases}
    listed_len: dict[int, int] = {}
    by_term = {t: [p.index for p in plan.phrases if plan.terms[p.index] == t] for t in terms}
    for term, aid, tn, bn, d in session.execute(
        text(f"SELECT term, article_id, title_n, body_n, len FROM {TOP} WHERE term IN (SELECT value FROM json_each(:t)) LIMIT :n"),  # noqa: S608  # nosec B608 # a module constant
        {"t": _json(terms), "n": sum(int(meta[t][10]) for t in terms) + 1},  # more rows than the lists say are refused below
    ):
        aid = int(aid)
        if int(tn) < 0 or int(bn) < 0:
            return no("bad_list", terms)
        if aid in changed or aid > watermark:
            continue
        for pi in by_term[str(term)]:
            counts[pi][aid] = (int(tn), int(bn))
        listed_len[aid] = int(d)
    # The reads above are separate statements: a list built again, or dropped, between them would mix two builds. The same
    # lists (same build, same rows) and the same state are read again; anything else and the full ranking answers.
    again = {
        str(r[0]): r for r in session.execute(
            text(f"SELECT term, wt, wb, rows, tokens, hits, watermark, change_seq, bound, depth, n, rowid FROM {WORDS}"  # noqa: S608  # nosec B608 # a module constant
                 " WHERE term IN (SELECT value FROM json_each(:t))"),
            {"t": _json(terms)},
        )
    }
    held = {str(r[0]): int(r[1]) for r in session.execute(
        text(f"SELECT term, count(*) FROM {TOP} WHERE term IN (SELECT value FROM json_each(:t)) GROUP BY term"),  # noqa: S608  # nosec B608 # a module constant
        {"t": _json(terms)},
    )}
    if again != meta or _state(session) != (gen, tok) or any(held.get(t, 0) != int(meta[t][10]) for t in terms):
        return no("moved")
    cands = sorted(set(listed_len) | {i for i in changed if i <= watermark} | set(tail_ids))
    keep = _gated(session, cands, gate)
    lengths: dict[int, int] = {}
    for at in range(0, len(keep), gr._CHUNK):
        for rid, sz in session.execute(
            text("SELECT id, sz FROM article_fts_docsize WHERE id IN (SELECT value FROM json_each(:ids))"),
            {"ids": gr._ids_json(keep[at : at + gr._CHUNK])},
        ):
            lengths[int(rid)] = gr._row_length(sz)
    for aid in keep:
        if aid in listed_len and aid not in changed and lengths.get(aid) != listed_len[aid]:
            return no("length_moved", terms)  # a rewrite no trigger saw: never trusted
    keep = [i for i in keep if i in lengths]  # an article gone from the index
    known: dict[int, set[int]] = {i: {pi for pi in counts if i in counts[pi]} for i in keep}
    # A rewritten row's listed counts are gone, and a new one (one prefix alone) has none: nothing bounds them, read before
    # either can be ranked.
    rewritten = {i for i in keep if i in changed or i > watermark}
    for i in rewritten:
        known[i] = set()
    positive = [p.index for p in plan.phrases]
    unseen = sum(bound_of[pi] for pi in positive)
    shared = gr.Shared(rows=totals.rows, avgdl=avgdl, idf=idf_now)
    fc = gr.FileCounts(totals, hits, lengths, counts)

    def exact(ids: list[int]) -> dict[int, float]:
        return gr.score_rows(plan.tree, plan.phrases, fc, shared, (wt, wb), ids)

    def term_score(pi: int, i: int) -> float:
        t_n, b_n = counts[pi][i]
        a = gr._freq(t_n, b_n, (wt, wb))
        return idf_now[pi] * ((a * (gr.K1 + 1.0)) / (a + gr.K1 * (1 - gr.B + gr.B * lengths[i] / avgdl)))

    scores: dict[int, float] = {}  # bm25 (negative) of every candidate whose counts are all known
    upper: dict[int, float] = {}
    for i in keep:
        if len(known[i]) == len(positive) and i not in rewritten:
            s = exact([i])[i]
            if s < 0.0:
                scores[i] = s
        elif i in rewritten:
            upper[i] = float("inf")
        else:
            upper[i] = sum(term_score(pi, i) for pi in known[i]) + sum(bound_of[pi] for pi in positive if pi not in known[i])
    tail: dict[int, float] = {}
    if alone:
        new_held = int(session.execute(text("SELECT count(*) FROM articles WHERE id IN (SELECT value FROM json_each(:ids))"),
                                       {"ids": gr._ids_json(tail_ids)}).scalar() or 0) if tail_ids else 0
        if new_held != len(tail_ids):
            return no("orphan")  # an index row whose article is gone (a damaged index), as below
    else:
        # The new articles, ranked by FTS5 among themselves (they hold their own exact scores).
        sql, bound = fts._ranked_sql(plan.match, "article_fts.rowid > :oo_top_w", {"oo_top_w": watermark}, weights=(wt, wb),
                                     exclude_quarantined=True, limit=k, with_score=True)
        tail = {int(r[0]): float(r[1]) for r in session.execute(text(sql), bound).fetchall()}
        if len(_gated(session, list(tail), gate)) != len(tail):
            return no("orphan")  # an index row whose article is gone (a damaged index): the full ranking leaves it out
    reads_done = 0
    while True:
        merged = sorted([*scores.items(), *tail.items()], key=lambda x: (x[1], x[0]))
        kth = -merged[k - 1][1] if len(merged) >= k else None
        pending = sorted(upper.items(), key=lambda x: -x[1])
        best_pending = pending[0][1] if pending else 0.0
        if kth is not None and (not pending or kth > best_pending * (1 + MARGIN) + 1e-300):
            break
        if not pending:
            break
        batch = [i for i, _ in pending[:64]]
        reads_done += sum(1 for i in batch if i <= watermark)  # a prefix alone's new rows have their own limit (MAX_TAIL_READS)
        if reads_done > MAX_READS:
            return no("too_many_reads", stale)
        try:
            fresh = gr._read_candidates(reads, plan.phrases, batch, totals, {p.match: hits[p.index] for p in plan.phrases},
                                        from_text=alone, go_on=go_on)
        except gr.TextMoved:
            return no("length_moved", terms)
        for p in plan.phrases:
            got = fresh[1].get(p.match, {})
            for i in batch:
                if i in got:
                    counts[p.index][i] = got[i]
                else:
                    counts[p.index].pop(i, None)
        for i in batch:
            lengths[i] = fresh[0].get(i, lengths.get(i, 0))
            del upper[i]
            present = {pi for pi in counts if i in counts[pi]}
            if present:
                s = exact([i])[i]
                if s < 0.0:
                    scores[i] = s
    merged = sorted([*scores.items(), *tail.items()], key=lambda x: (x[1], x[0]))
    if len(merged) < k:
        return no("short")
    kth = -merged[k - 1][1]
    if check_bound and not kth > unseen * (1 + MARGIN):
        return no("bound", stale)
    if alone:
        # Scores here carry the build's IDF, FTS5's the current one: two rows within rounding of each other could round
        # equal under one and not the other, and the article-number tie-break then orders them differently (Opus read).
        # Equal scores are a true tie only for rows with the same counts and length (bit-identical under any IDF).
        pi0 = plan.phrases[0].index
        for a, b in zip(merged[:k], merged[1 : k + 1], strict=False):
            if abs(a[1] - b[1]) > MARGIN * abs(b[1]):
                continue
            same = a[1] == b[1] and counts[pi0].get(a[0]) == counts[pi0].get(b[0]) and lengths.get(a[0]) == lengths.get(b[0])
            if not same:
                return no("near_tie")
    after = gr.file_totals(reads)
    if after is None or after.key != totals.key:
        return no("moved")
    _count("used")
    if outcome is not None:
        outcome.append(Outcome(True, "used", tuple(stale)))
    return [i for i, _ in merged[:k]]


def _length_growth(avgdl_now: float, avgdl_then: float) -> float:
    """How much a row's term can have grown since the build through the average length alone (``f`` grows by at most this)."""
    return max(1.0, avgdl_now / avgdl_then)


def _json(items: Sequence[Any]) -> str:
    import json

    return json.dumps(list(items))


def _gated(session: Any, ids: list[int], gate: str) -> list[int]:
    """The ids the ranked query's gate keeps (and that are still articles), in order."""
    from src.database import global_rank as gr

    if not ids:
        return []
    where = gate.replace("article_fts.rowid", "a.id")
    out: list[int] = []
    for at in range(0, len(ids), gr._CHUNK):
        out.extend(int(r[0]) for r in session.execute(
            text(f"SELECT a.id FROM articles a WHERE a.id IN (SELECT value FROM json_each(:ids)){where}"),  # nosec B608 # the module gate fragment
            {"ids": gr._ids_json(ids[at : at + gr._CHUNK])},
        ))
    return sorted(out)


# --------------------------------------------------------------------------- #
# Which words are listed, and the background builder (R1057)
# --------------------------------------------------------------------------- #


_TEMP_VOCAB = "temp.oo_fts_top_vocab"


def wanted_terms(session: Any, *, cap: int | None = None, stop: threading.Event | None = None,
                 floor: int | None = None) -> list[str]:
    """The words to list: every index term held by at least :func:`min_articles` articles, the commonest first, at most
    ``cap`` (default :data:`MAX_WORDS`). Chosen from the index alone, never from what was searched (R1021: with search history off nothing
    about a query is written, and these lists are written).

    The cap is SHARED BETWEEN SCRIPTS as the prefixes' is (:func:`_share_cap`, Plan on row 1104 B): a script's commonest words
    get its share of the slots, so a large language cannot fill the cap and leave a smaller one none.

    One pass over the vocabulary in bounded memory (security read B): the scripts' weights are summed as it goes, and each
    script keeps at most its ``cap`` commonest words (no script can take more than ``cap``), whatever the floor lets through.
    ``stop`` interrupts the pass (none is chosen then). ``floor`` (default :func:`min_articles`): a library part's own
    (row 1105 A, :data:`fts_top_parts.part_min`)."""
    cap = MAX_WORDS if cap is None else int(cap)
    if cap <= 0:
        return []
    floor = min_articles() if floor is None else int(floor)
    weight: dict[str, int] = {}
    best: dict[str, list[tuple[int, str]]] = {}  # script -> its commonest qualifying words seen so far, at most 2 * cap
    script_of: dict[str, str] = {}
    # A temp virtual table holds no data of its own (it reads the index); it is not a table of the store. Made on the
    # connection directly: through the session a CREATE would count as a write and take the writer gate for the whole scan.
    con = session.connection()
    con.exec_driver_sql(f"CREATE VIRTUAL TABLE IF NOT EXISTS {_TEMP_VOCAB} USING fts5vocab(main, article_fts, row)")
    reading = None
    try:
        if stop is not None:  # a stop interrupts the pass, as it does a build's reads
            reading = (stop, con.connection.dbapi_connection)
            with _READING_LOCK:
                _READING.append(reading)
        for seen, (term, docs) in enumerate(session.execute(text(f"SELECT term, doc FROM {_TEMP_VOCAB}"))):  # noqa: S608  # nosec B608 # a module constant
            if stop is not None and seen % 65536 == 0 and stop.is_set():
                return []
            if not term:  # a NULL or empty term names no word
                continue
            term, docs = str(term), int(docs or 0)
            sc = script_of.get(term[0])
            if sc is None:  # one Unicode name lookup per first character, not per word (security read A)
                sc = script_of[term[0]] = _script(term[0])
            weight[sc] = weight.get(sc, 0) + docs
            if docs < floor:
                continue
            kept = best.setdefault(sc, [])
            kept.append((-docs, term))
            if len(kept) < 2 * cap:  # the guard-clause form (R163)
                continue
            kept.sort()  # keep the script's commonest ``cap``: memory stays bounded by scripts x cap
            del kept[cap:]
    finally:
        if reading is not None:
            with _READING_LOCK:
                _READING.remove(reading)
        con.exec_driver_sql(f"DROP TABLE IF EXISTS {_TEMP_VOCAB}")
    if stop is not None and stop.is_set():
        return []
    found = sorted(w for kept in best.values() for w in kept)
    found_by_docs = [(-d, t) for d, t in found]  # commonest first, then by term, as ORDER BY doc DESC, term
    if len(found_by_docs) <= cap:  # every word past the floor fits: no share to work out
        return [t for _d, t in found_by_docs]
    return _share_cap(found_by_docs, weight, cap)


def _script(ch: str) -> str:
    """The script a word's first character is written in (``LATIN``, ``CYRILLIC``, ``ARABIC``, ``CJK``...), from its Unicode
    name; digits are ``DIGIT``. Only used to share :data:`MAX_WORDS` and :data:`MAX_PREFIXES` between the library's scripts."""
    import unicodedata

    name = unicodedata.name(ch, "")
    return name.split(" ", 1)[0] if name else "OTHER"


def wanted_prefixes(session: Any, *, cap: int | None = None, stop: threading.Event | None = None,
                    floor: int | None = None) -> list[str]:
    """The prefixes to list (row 1104 B): every prefix of :data:`PREFIX_LENGTHS` characters that two or more index words start
    with and whose words' article counts add up to at least :func:`min_articles` (the build then counts the articles holding
    any of them and lists the prefix only when they are at least that many), as ``prefix*``.

    Chosen from the index's statistics alone, like the words (R1021). The cap is SHARED BETWEEN SCRIPTS by their share of the
    index (the sum of their words' article counts), so one language cannot starve another in a mixed library: each script first
    gets its share of the cap, filled with its commonest prefixes, then any slot a script leaves unused goes to the commonest
    prefixes left, whatever their script. Prefixes of one script (en, fr and de all write ``con``) serve every language
    written in it.

    Bounded memory (security read B: a CJK index has millions of distinct short prefixes): the vocabulary comes in term order,
    so the words under a prefix are one run, summed with one running total per length and kept only when past the floor.
    ``stop`` interrupts the pass (none is chosen then). ``floor`` as :func:`wanted_terms`'s."""
    cap = MAX_PREFIXES if cap is None else int(cap)
    if cap <= 0:
        return []
    floor = min_articles() if floor is None else int(floor)
    con = session.connection()
    con.exec_driver_sql(f"CREATE VIRTUAL TABLE IF NOT EXISTS {_TEMP_VOCAB} USING fts5vocab(main, article_fts, row)")
    # One pass over the vocabulary (each read of an fts5vocab table reads the whole index: about 4 s at 1M articles).
    by_first: dict[str, int] = {}
    kept: dict[str, int] = {}  # prefix -> sum of its words' article counts, only past the floor
    run: dict[int, list] = {n: ["", 0, 0] for n in PREFIX_LENGTHS}  # length -> [prefix, words, sum]

    def close_run(r: list) -> None:
        if r[1] >= 2 and r[2] >= floor:
            kept[r[0]] = kept.get(r[0], 0) + r[2]  # a run seen twice (an order not by term) adds up

    reading = None
    try:
        if stop is not None:  # a stop interrupts the pass, as it does a build's reads
            reading = (stop, con.connection.dbapi_connection)
            with _READING_LOCK:
                _READING.append(reading)
        for seen, (term, docs) in enumerate(session.execute(text(f"SELECT term, doc FROM {_TEMP_VOCAB}"))):  # noqa: S608  # nosec B608 # a module constant
            if stop is not None and seen % 65536 == 0 and stop.is_set():
                return []
            if not term:  # a NULL or empty term (an index can hold one) names no prefix
                continue
            term, docs = str(term), int(docs or 0)
            by_first[term[0]] = by_first.get(term[0], 0) + docs
            for n in PREFIX_LENGTHS:
                r = run[n]
                if len(term) < n:  # the guard-clause form: no loop here ends in a bare ``if`` (R163)
                    continue
                if term[:n] != r[0]:
                    close_run(r)
                    r[0], r[1], r[2] = term[:n], 0, 0
                r[1] += 1
                r[2] += docs
        for r in run.values():
            close_run(r)
    finally:
        if reading is not None:
            with _READING_LOCK:
                _READING.remove(reading)
        con.exec_driver_sql(f"DROP TABLE IF EXISTS {_TEMP_VOCAB}")
    if stop is not None and stop.is_set():
        return []
    weight: dict[str, int] = {}
    for ch, docs in by_first.items():
        sc = _script(ch)
        weight[sc] = weight.get(sc, 0) + docs
    found = [(n, pre + "*") for pre, n in kept.items()]
    found.sort(key=lambda x: (-x[0], x[1]))
    return _share_cap(found, weight, cap)


def _share_cap(found: list[tuple[int, str]], weight: dict[str, int], cap: int) -> list[str]:
    """``cap`` of the ``(articles, term)`` in ``found`` (commonest first), shared between scripts by ``weight`` (each script's
    article-count total over the whole index): each script's share first, its commonest terms first, then any slot a script
    leaves unused to the commonest terms left. Returned commonest first."""
    total = sum(weight.values()) or 1
    share = {sc: int(cap * w // total) for sc, w in weight.items()}
    chosen: list[str] = []
    taken: set[str] = set()
    used: dict[str, int] = {}
    for _docs, term in found:  # each script's share first, its commonest terms first
        sc = _script(term[0])
        if used.get(sc, 0) < share.get(sc, 0):
            used[sc] = used.get(sc, 0) + 1
            chosen.append(term)
            taken.add(term)
    for _docs, term in found:  # then the slots left over, to the commonest terms left
        if len(chosen) >= cap:
            break
        if term not in taken:
            chosen.append(term)
            taken.add(term)
    order = {t: i for i, (_d, t) in enumerate(found)}
    return sorted(chosen[:cap], key=lambda t: order[t])


def due_terms(session: Any, want: list[str] | None = None, *, stop: threading.Event | None = None,
              busy: Callable[[], bool] | None = None, complete: list[bool] | None = None) -> list[str]:
    """The words whose list is missing, or worth building again (the statistics drifted past :data:`MAX_DRIFT`, too many new
    articles above its watermark, or too many rewritten ones): missing ones first. A prefix list is never counted here (each
    count merges every word's posting list): a prefix alone is ranked with the IDF its list was built under, so only the
    average length, its new rows (more than half of :data:`MAX_TAIL_READS`) and the rewrites decide. ``stop`` or ``busy``
    (a collection pass, an import) ends the look early with what is known so far."""
    from src.database import global_rank as gr

    if want is None:
        want = wanted_terms(session, stop=stop)
    if not want:
        return []
    totals = gr.file_totals(gr._SessionReads(session))
    if totals is None:
        return []
    listed = {}
    if _has_tables(session):
        listed = {str(r[0]): r for r in session.execute(text(f"SELECT term, rows, tokens, hits, watermark, change_seq FROM {WORDS}"))}  # noqa: S608  # nosec B608 # a module constant
    missing = [w for w in want if w not in listed]
    again = []
    if listed:
        changes_max = int(session.execute(text(f"SELECT coalesce(max(seq), 0) FROM {CHANGES}")).scalar() or 0)  # noqa: S608  # nosec B608 # a module constant
        avgdl = totals.tokens / totals.rows
        for w in want:
            m = listed.get(w)
            if (stop is not None and stop.is_set()) or (busy is not None and busy()):
                if complete is not None:
                    complete[0] = False  # not looked at to the end: the pass looks again
                break
            if m is None:
                continue
            tail = int(session.execute(text("SELECT count(*) FROM article_fts_docsize WHERE id > :w"), {"w": int(m[4])}).scalar() or 0)
            drift = avgdl / (float(m[2]) / float(m[1]))
            if is_prefix(w):
                tail_limit = MAX_TAIL_READS // 2
            else:
                hits = int(session.execute(text("SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q)"),
                                           {"q": match_of(w)}).scalar() or 0)
                drift = max(drift, gr.idf(totals.rows, hits) / gr.idf(int(m[1]), int(m[3])))
                tail_limit = int(MAX_TAIL_FRACTION * totals.rows)
            if drift > MAX_DRIFT or tail > tail_limit or changes_max - int(m[5]) > MAX_CHANGED // 2:
                again.append(w)
    return missing + again


class Builder:
    """Builds the lists while the machine is idle (R1057): never during an import or re-index, never at opening (it waits
    :data:`START_DELAY_S` after it is started), giving the writer gate back between words, stoppable. It looks again after
    an import or re-index (:meth:`poke`) and otherwise every :data:`PERIOD_S`. It learns nothing from searches."""

    START_DELAY_S = 120.0
    PERIOD_S = 900.0
    #: How often a builder that gave way to an import, a re-index or a collection pass looks again.
    BUSY_POLL_S = 5.0

    def __init__(self, session_factory: Callable[[], Any] | None = None) -> None:
        self._last_key: bytes | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._session_factory = session_factory
        self.built = 0
        #: Prefixes whose words add up past the threshold but whose articles were counted under it, per index state (a
        #: prefix's words can share articles): not built, and not counted again until the index moves.
        self._below: dict[bytes, set[str]] = {}

    def start(self, *, delay_s: float | None = None) -> None:
        if os.getenv("OO_SEARCH_TOP_AUTOSTART", "1") == "0":
            return  # the test suite's switch (tests/conftest.py): no builder thread outlives a test
        with self._lock:
            if self._thread is not None and self._thread.is_alive() and self._stop.is_set():
                self._thread.join(5.0)  # stopped a moment ago (a shutdown, then an unlock): let it end, then start again
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._builder_loop, args=(self.START_DELAY_S if delay_s is None else delay_s,),
                                            name="oo-search-top", daemon=True)
            self._thread.start()

    def poke(self) -> None:
        """An import or re-index finished: look again once the machine is idle."""
        self._last_key = None
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with _READING_LOCK:  # held while the build reads on it, so the connection is still the build's
            _interrupt_locked(self._stop)

    def _session(self) -> Any:
        if self._session_factory is not None:
            return self._session_factory()
        from src.database.session import SessionLocal

        return SessionLocal()

    @staticmethod
    def _busy() -> bool:
        """An import, a re-index or another exclusive operation holds the machine, or a collection pass is running."""
        try:
            from src.scheduler.runner import get_scheduler, owns_the_machine

            if owns_the_machine():
                return True
            sched = get_scheduler()
            with sched._state_lock:
                return bool(sched._active)
        except Exception:  # noqa: BLE001 - an unreadable scheduler is never "idle"
            return True

    def _builder_loop(self, delay_s: float) -> None:
        self._stop.wait(delay_s)
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.pass_once()
            except Exception as exc:  # noqa: BLE001 - a list is never needed: the search keeps ranking every match
                from src.monitoring.engine_text import engine_text

                if self._stop.is_set():
                    _LOG.debug("search top lists: stopped (%s)", engine_text(exc))
                    break
                _LOG.warning("search top lists not built: %s", engine_text(exc))
            self._wake.wait(self.PERIOD_S)

    def pass_once(self) -> int:
        """Build every due list once (idle only); the number built. Nothing is read when the index has not moved since the
        last pass; the change log is trimmed every pass; with the lists turned off they are emptied."""
        from src.database import global_rank as gr
        from src.database.writer import connection_first, write_lock

        while self._busy() and not self._stop.is_set():
            self._stop.wait(self.BUSY_POLL_S)
        if self._stop.is_set():
            return 0
        s = self._session()
        try:
            if not enabled():
                if _has_tables(s) and s.execute(text(f"SELECT EXISTS (SELECT 1 FROM {WORDS}) OR EXISTS (SELECT 1 FROM {CHANGES})")).scalar():  # noqa: S608  # nosec B608 # module constants
                    s.rollback()
                    connection_first(s)
                    con = s.connection()
                    with write_lock():
                        forget_all(con)
                        s.commit()
                return 0
            totals = gr.file_totals(gr._SessionReads(s))
            s.rollback()
            if totals is None or totals.key == self._last_key:
                return 0
            want = wanted_terms(s, stop=self._stop) + wanted_prefixes(s, stop=self._stop)
            if self._stop.is_set():
                return 0
            complete = [True]
            terms = due_terms(s, want, stop=self._stop, busy=self._busy, complete=complete)
            s.rollback()
            if _has_tables(s):
                keep = set(want)
                gone = [str(r[0]) for r in s.execute(text(f"SELECT term FROM {WORDS}"))  # noqa: S608  # nosec B608 # a module constant
                        if str(r[0]) not in keep]
                s.rollback()
                connection_first(s)
                with write_lock():
                    for g in gone:  # no longer common enough: its list goes, and no change mark is pinned by it
                        s.execute(text(f"DELETE FROM {TOP} WHERE term = :t"), {"t": g})  # noqa: S608  # nosec B608 # a module constant
                        s.execute(text(f"DELETE FROM {WORDS} WHERE term = :t"), {"t": g})  # noqa: S608  # nosec B608 # a module constant
                    _prune_changes(s)
                    s.commit()
            n = 0
            for term in terms:
                if self._stop.is_set():
                    break
                while self._busy() and not self._stop.is_set():
                    self._stop.wait(self.BUSY_POLL_S)
                if self._stop.is_set():
                    break
                if term in self._below.get(totals.key, ()):
                    continue  # its articles were counted under the threshold on this same index: not counted again
                if build_term(s, term, stop=self._stop, min_hits=min_articles() if is_prefix(term) else 0):
                    n += 1
                    self.built += 1
                elif is_prefix(term) and not self._stop.is_set():
                    self._below = {totals.key: self._below.get(totals.key, set()) | {term}}
            if not self._stop.is_set() and complete[0]:
                self._last_key = totals.key  # a look cut short by a collection pass is made again next pass
            return n
        finally:
            s.close()


BUILDER = Builder()


def top_page(session: Any, query: str, k: int, *, cap: int, expand: Any = None, near_default: int | None = None,
             exact: bool = False) -> list[int] | None:
    """:func:`_top_page`, and None on a database error in the lists: a list is never needed, the search ranks every match."""
    import sqlite3

    from sqlalchemy.exc import DBAPIError

    from src.database.fts import SearchQueryError

    try:
        return _top_page(session, query, k, cap=cap, expand=expand, near_default=near_default, exact=exact)
    except (sqlite3.Error, DBAPIError) as exc:
        from src.monitoring.engine_text import engine_text

        _count("error")
        _LOG.warning("search top lists not read: %s", engine_text(exc))
        session.rollback()
        return None
    except SearchQueryError:
        raise  # the query cannot be read (a ValueError): the caller's refusal, never a fallback
    except (TypeError, ValueError, IndexError, ArithmeticError) as exc:
        # Row 1270: a stored value no build writes (the tables are not STRICT), or one that would take unbounded work to use:
        # ranked as before, as over parts (fts_top_parts). A bug of these classes would fall back too, so its class is logged.
        _count("bad_value")
        _LOG.warning("search top lists: a stored value could not be used (%s)", type(exc).__name__)
        return None


def _lone_prefix_backlog(session: Any, plan: Plan) -> bool:
    """A prefix alone whose list has more than :data:`MAX_TAIL_READS` new rows above its watermark (its page refuses)."""
    if len(plan.phrases) != 1 or plan.tree.kind != "phrase" or not is_prefix(plan.terms[plan.phrases[0].index]):
        return False
    w = session.execute(text(f"SELECT watermark FROM {WORDS} WHERE term = :t"), {"t": plan.terms[plan.phrases[0].index]}).scalar()  # noqa: S608  # nosec B608 # a module constant
    if w is None:
        return False
    return session.execute(text("SELECT count(*) FROM (SELECT 1 FROM article_fts_docsize WHERE id > :w LIMIT :n)"),
                           {"w": int(w), "n": MAX_TAIL_READS + 1}).scalar() > MAX_TAIL_READS


def _capped_by_list(session: Any, plan: Plan, cap: int, gate: str) -> bool:
    """True when a one-prefix search provably holds more than ``cap`` articles the gate keeps, read from its list's record
    without an FTS5 read of the prefix (row 1104 B: each merges every word's posting list). A lower bound: the articles the
    prefix was in at the build, less every article that can have left it since (each logged rewrite twice over, as a rewrite
    and as a freed number taken again at or below the watermark, and every row gone from at or below the watermark) and
    every article the gate leaves out. False (count as before) for any other query or when the bound is not past the cap."""
    from src.database import global_rank as gr

    if len(plan.phrases) != 1 or plan.tree.kind != "phrase" or not is_prefix(plan.terms[plan.phrases[0].index]):
        return False
    m = session.execute(text(f"SELECT hits, rows, watermark, change_seq FROM {WORDS} WHERE term = :t"),  # noqa: S608  # nosec B608 # a module constant
                        {"t": plan.terms[plan.phrases[0].index]}).fetchone()
    reads = gr._SessionReads(session)
    totals = gr.file_totals(reads)
    if m is None or totals is None:
        return False
    tail = int(session.execute(text("SELECT count(*) FROM article_fts_docsize WHERE id > :w"), {"w": int(m[2])}).scalar() or 0)
    gone = max(0, int(m[1]) - (totals.rows - tail))
    changed = int(session.execute(text(f"SELECT count(*) FROM {CHANGES} WHERE seq > :s"), {"s": int(m[3])}).scalar() or 0)  # noqa: S608  # nosec B608 # a module constant
    left_out = int(session.execute(text("SELECT count(*) FROM articles a WHERE NOT (1" + gate.replace("article_fts.rowid", "a.id") + ")")).scalar() or 0)  # nosec B608 # the module gate fragment
    after = gr.file_totals(reads)
    again = session.execute(text(f"SELECT hits, rows, watermark, change_seq FROM {WORDS} WHERE term = :t"),  # noqa: S608  # nosec B608 # a module constant
                            {"t": plan.terms[plan.phrases[0].index]}).fetchone()
    if after is None or after.key != totals.key or again is None or tuple(again) != tuple(m):
        # A write landed between the reads, or the list was built again (its build prunes the change log, which the index's
        # key does not see): counted as before (security read A, row 1104 B).
        return False
    return int(m[0]) - gone - 2 * changed - left_out > cap


def _top_page(session: Any, query: str, k: int, *, cap: int, expand: Any = None, near_default: int | None = None,
              exact: bool = False) -> list[int] | None:
    """The user list's first ``k`` relevance-ordered ids for ``query`` from the lists, or None (the caller ranks every match).

    Only for a search whose list is capped (more than ``cap`` articles pass the user gate, so the list's total is the cap and
    says so, R864), of plain words, with no field or exact-phrase condition. Which words have lists is decided from the
    index's statistics alone (:func:`wanted_terms`); a search never asks for one (R1021)."""
    from src.database import fts

    if not enabled() or k <= 0 or k > DEPTH or k > cap or not _has_tables(session):
        return None  # no lists (most libraries under 100,000 articles a word): nothing else is read
    match, neg, extra, _params, has = fts._grammar_sql(
        query, expand=expand, near_default=fts.NEAR_DEFAULT if near_default is None else near_default, exact=exact,
        outer="article_fts.rowid",
    )
    if not has or match is None or neg or extra:
        return None
    plan = plan_of(session, match)
    if plan is None:
        return None
    gate = fts._user_gate()
    if _lone_prefix_backlog(session, plan):
        _count("stale")
        return None  # its page would refuse anyway: no count of the prefix first (each merges every word's posting list)
    if not _capped_by_list(session, plan, cap, gate):
        n = session.execute(
            text("SELECT count(*) FROM (SELECT rowid FROM article_fts WHERE article_fts MATCH :q" + gate + " LIMIT :lim)"),  # nosec B608 # the module gate fragment
            {"q": match, "lim": cap + 1},
        ).scalar()
        if int(n or 0) <= cap:
            return None  # the list's total is a real count here: the full ranking answers it (it is not slow at this size)
    outcome: list[Outcome] = []
    ids = _budgeted_page(session, plan, k, gate, outcome)
    for _ in range(2):  # the index moved during the read (a collector write): read again rather than rank every match
        if ids is not None or not outcome or outcome[-1].reason != "moved":
            break
        session.rollback()
        ids = _budgeted_page(session, plan, k, gate, outcome)
    return ids


def _budgeted_page(session: Any, plan: Plan, k: int, gate: str, outcome: list[Outcome]) -> list[int] | None:
    from src.database import global_rank as gr

    with gr.scoring_budget():
        return page(session, plan, k, gate=gate, outcome=outcome)

