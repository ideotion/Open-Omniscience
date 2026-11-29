"""The text search's RESOLVE step: which of the ids full-text search matched exist, pass the
quarantine gate and the filters, and what each one's sort value is (row 504; row 492 measured it).

The resolve used to run a statement per 900 ids, each reading one TABLE ROW per id. That row
read was 65-85% of a broad search, and on field-size bodies (~32 KB) every sort column stored
after ``content`` (date, words, language, sentiment, top-keyword) walked the row's whole overflow
chain: 1.8-1.9 s for 20,000 matches on an encrypted 100k-article file, against 31-74 ms when an
index already on the table answered instead (measured, encrypted, row 492's harness).

Two forms, chosen per call, and the same rows either way:

* the ROW form (row 504's C1a): today's query, as ONE statement over ``json_each(:ids)`` instead of
  one per 900 ids. Used for narrow matches, with any structured filter, when the reader includes
  quarantined items, and whenever the index is missing.
* the INDEX form (row 504's C1): the same question asked of the sort column's own index with
  ``INDEXED BY``, one scan of the index and no table row read. An index scan costs in proportion
  to the CORPUS, the row form in proportion to the MATCHES, so it is chosen only when the matches
  are many for the size of the store (:func:`use_index_form`).

``INDEXED BY`` fails the statement when the index is absent (a boot heal not yet run, a renamed
index), so the schema is asked FIRST and a missing index takes the row form; a statement that fails
is raised, never retried with the other plan (``source_article_counts``'s rule).

Segment search (R826) does NOT call this yet: it still resolves each segment's ids in its own chunk loop
(``_query_segmented``), and lane S wires it here after row 504. :func:`resolve_rows` takes the connection
it runs on so that it can. The index is looked
up in that connection's own schema, and the source sort's unqualified ``sources`` resolves to the
segment's TEMP mirror (``segment_search``), which shadows any table of that name in the file.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Integer, bindparam, func, select, text

from src.database.models import Article, Source

# sort -> (the index answering it, the column read from that index). relevance and keyword_count
# need only the id, which every index carries; idx_article_quarantined also holds the gate itself.
_INDEX_FOR: dict[str | None, tuple[str, str | None]] = {
    "date": ("idx_article_published_at", "published_at"),
    "title": ("idx_article_title_nocase", "title"),
    "language": ("idx_article_language", "language"),
    "words": ("idx_article_word_count", "word_count"),
    "sentiment": ("idx_article_sentiment", "sentiment_score"),
    "top_keyword": ("idx_article_top_keyword", "top_keyword_count"),
    "source": ("idx_article_source_id", None),  # the name comes from ``sources`` by its primary key
}
_ID_ONLY_INDEX = "idx_article_quarantined"

# The index form is used when ``matches >= max(INDEX_FORM_MIN_IDS, store_rows // INDEX_FORM_RATIO)``.
# Measured on encrypted files with row 492's harness (both sweeps in the row 504 PR, identical rows
# at every point): a row read costs about 30-40 us per match (90 us for an after-content column on
# field-size bodies) whatever the store size, an index scan about 50-130 ns per article in the store.
# At 1M articles the warm crossover lies between 4,000 and 8,000 matches (store/150 = 6,667); at
# 100k with field-size bodies the index form wins cold from 250 matches and warm from about 1,500,
# and below 1,000 the row form's warm win is a few milliseconds, so the floor is 1,000.
INDEX_FORM_MIN_IDS = 1000
INDEX_FORM_RATIO = 150


def _ids_param(ids: list[int]) -> str:
    return json.dumps([int(i) for i in ids])


def _have_index(conn: Any, name: str) -> bool:
    """Whether ``name`` is an index of this store: one read of the schema table, asked before the statement."""
    found = conn.execute(
        text("SELECT count(*) FROM sqlite_master WHERE type = 'index' AND name = :n"), {"n": name}
    ).scalar()
    return int(found or 0) == 1


def _dialect(conn: Any) -> str:
    bind = conn.get_bind() if hasattr(conn, "get_bind") else conn
    return str(bind.dialect.name)


def index_for(sort_by: str | None) -> str:
    return _INDEX_FOR[sort_by][0] if sort_by in _INDEX_FOR else _ID_ONLY_INDEX


def use_index_form(conn: Any, sort_by: str | None, n_ids: int, *, plain_gate: bool, has_filters: bool) -> str | None:
    """The index to answer this resolve with, or ``None`` for the row form.

    ``plain_gate`` is the default gate (quarantined articles left out). A reader who includes
    quarantined items, or any structured filter, takes the row form: those conditions read columns
    no single index carries."""
    if not plain_gate or has_filters or _dialect(conn) != "sqlite":
        return None
    if sort_by not in _INDEX_FOR:
        # id only (relevance, keyword_count): a SEEK per id on (quarantined, rowid), whatever the size of the
        # store, since the index is a small fraction of the table's pages (lane F, row 507).
        return _ID_ONLY_INDEX if _have_index(conn, _ID_ONLY_INDEX) else None
    if n_ids < INDEX_FORM_MIN_IDS:
        return None
    # max(id) is one step down the primary key, and never below the row count, so a store with gaps
    # in its ids only takes the row form more often.
    store_rows = int(conn.execute(text("SELECT coalesce(max(id), 0) FROM articles")).scalar() or 0)
    if n_ids < store_rows // INDEX_FORM_RATIO:
        return None
    name = index_for(sort_by)
    return name if _have_index(conn, name) else None


def _index_statement(sort_by: str | None, index: str):
    """The resolve asked of ``index``: ids (and the sort value) of the matches that are not quarantined.

    The gate is browse's ``id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)``, answered by
    ``idx_article_quarantined``, the same meaning as ``quarantined IS NOT 1`` (a never-judged NULL is
    kept); on the quarantined index itself the flag is read from the index directly."""
    ids_in = "a.id IN (SELECT value FROM json_each(:ids))"
    if index == _ID_ONLY_INDEX:
        # Seeks on (quarantined, rowid), never a scan of the index: kept = judged not quarantined (0), never judged
        # (NULL), and any other stored value. The app writes only 0, 1 and NULL, but the column has no CHECK and an
        # additive restore copies a foreign file's value as it is ('true', 2, 0.5 stay as written under NUMERIC
        # affinity), so a third branch takes every value but 0 and 1 by range -- empty, and so free, in a store the
        # app wrote. Together they are exactly ``quarantined IS NOT 1`` (row 504's independent read).
        one = f"SELECT a.id FROM articles AS a INDEXED BY {index} WHERE {{}} AND {ids_in}"  # nosec B608 # fixed names
        sql = " UNION ALL ".join(one.format(w) for w in (
            "a.quarantined = 0",
            "a.quarantined IS NULL",
            "(a.quarantined < 0 OR (a.quarantined > 0 AND a.quarantined < 1) OR a.quarantined > 1)",
        ))
        return text(sql).columns(id=Integer)
    gate = "a.id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)"
    if sort_by == "source":
        sql = (
            f"SELECT a.id, s.name FROM articles AS a INDEXED BY {index} "  # nosec B608 # fixed names
            f"LEFT OUTER JOIN sources AS s ON a.source_id = s.id WHERE {ids_in} AND {gate}"
        )
        return text(sql).columns(id=Integer, name=Source.name.type)
    col = _INDEX_FOR[sort_by][1]
    assert col is not None
    sql = f"SELECT a.id, a.{col} FROM articles AS a INDEXED BY {index} WHERE {ids_in} AND {gate}"  # nosec B608 # fixed names
    return text(sql).columns(id=Integer, **{col: Article.__table__.c[col].type})


def resolve_rows(
    conn: Any, id_q: Any, ids: list[int], q_gate: list, filters: list, sort_by: str | None, *, plain_gate: bool
) -> tuple[list[tuple], str]:
    """``(rows, form)``: ``(id,)`` or ``(id, sort value)`` for every id of ``ids`` that exists and passes
    ``q_gate`` and ``filters``, in no particular order, and which form answered (``"index"`` or ``"rows"``).

    ``conn`` is the ORM session (or a segment's connection) the statement runs on; ``id_q`` is the
    row form's id query (``_fts_id_query``), so both forms select the same columns of the same type."""
    from sqlalchemy import and_

    if not ids:
        return [], "rows"
    index = use_index_form(conn, sort_by, len(ids), plain_gate=plain_gate, has_filters=bool(filters))
    if index is not None:
        stmt = _index_statement(sort_by, index)
        return [tuple(r) for r in conn.execute(stmt, {"ids": _ids_param(ids)}).all()], "index"
    each = func.json_each(bindparam("ids", _ids_param(ids))).table_valued("value")
    q = id_q.filter(Article.id.in_(select(each.c.value)), *q_gate)
    if filters:
        q = q.filter(and_(*filters))
    return [tuple(r) for r in conn.execute(q.statement).all()], "rows"
