"""
Persist extracted keywords/entities as mentions, and backfill the corpus.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``index_article`` runs an extractor over one article and writes one
``KeywordMention`` per (article, keyword), upserting the ``Keyword`` row. It is
idempotent: re-indexing an article replaces its mentions. ``backfill_corpus``
indexes articles that have no mentions yet (used by the GUI's "index corpus"
action), in bounded batches so it never blocks.

Denormalised facets (``observed_on`` from the article date, ``country`` / ``city``
from its source) are written onto each mention so trend, map and per-region
queries stay single-scan.
"""

from __future__ import annotations

import contextlib
import functools
import logging
import time
from array import array
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import Table, bindparam, delete, func, insert, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from src.analytics.baseline import baseline_tags
from src.analytics.extract import ExtractedTerm
from src.analytics.managed import normalize_lang
from src.analytics.quarantine_scope import not_quarantined
from src.database.country_form import pins_form_for_each_call
from src.database.derived_views import KeywordMentionRead, require_mentions_view
from src.database.models import Article, Keyword, KeywordMention, KeywordTag, Source
from src.database.stand_in import not_a_stand_in_article_id
from src.monitoring import live_stats
from src.monitoring.engine_text import engine_text
from src.monitoring.secret_scrub import log_failure

_LOG = logging.getLogger(__name__)


# Leading articles stripped when matching a source's own name (multi-language,
# matching the catalog's languages — "The Moscow Times" also matches as
# "moscow times").
_LEADING_ARTICLES = {"the", "le", "la", "les", "el", "los", "las", "die", "der", "das", "il", "al"}


def top_keyword_of(contrib: Mapping[int, int]) -> tuple[int | None, int | None, int | None]:
    """This article's OWN top keyword, from its (keyword_id -> occurrences) map.

    Returns ``(representative_keyword_id, top_count, tied_n)`` for
    ``Article.top_keyword_id`` / ``top_keyword_count`` / ``top_keyword_tied_n``.

    PURE + total: no I/O, no session, no ordering assumption about ``contrib``. It is
    called from ``index_article`` with the map that function has ALREADY built to write
    the mention rows, so the whole precompute costs no extra query.

    THE HONESTY RULE THIS FUNCTION IMPLEMENTS, and the reason it is one function rather
    than an inline ``max()``:

      * ``top_count`` is the highest occurrence count reached by any single keyword. It
        is a measurement and is always safe to publish.
      * ``tied_n`` is how many keywords reached it. When that is more than 1 the article
        HAS no single top keyword, and any single answer would be a fabricated ranking.
      * ``keyword_id`` is therefore a deterministic REPRESENTATIVE -- the lowest id in the
        top set -- never a winner. "Lowest id" is chosen only because it is stable and
        reproducible (the same corpus yields the same answer twice, and a re-index does
        not silently reshuffle the Articles-tab sort); it carries no meaning of its own.
        A caller that renders the id without ``tied_n`` beside it is stating something
        the counts do not support.

    An empty map (an article with no keywords) returns ``(None, None, None)`` -- "no
    keywords", which readers must keep distinct from a NULL meaning "never computed"
    (an article indexed before these columns existed). Both are None here because this
    function only ever describes an article it has just seen; the never-computed case is
    the DB default and never reaches this code.

    Zero and negative counts are ignored: an occurrence count of 0 is not evidence of a
    top keyword, so a map of only-zero entries is treated as no keywords at all rather
    than manufacturing a top keyword with no occurrences behind it.
    """
    positive = {kid: n for kid, n in contrib.items() if int(n) > 0}
    if not positive:
        return (None, None, None)
    top = max(positive.values())
    tied = [kid for kid, n in positive.items() if n == top]
    return (min(tied), int(top), len(tied))


def mention_country(source_country: str | None, article_country: str | None) -> str | None:
    """The country a keyword mention carries, in canonical lowercase ISO-2: its SOURCE's, or the article's own when the
    source has none.

    THE ONE RULE for every writer of a keyword mention (collection, re-index, backfill, the import's carry, a library
    part). They used to differ: collection wrote the source's country, the others ``article.country``, which collection never
    sets, so a re-index or an import wrote NULL and those articles left every per-country figure."""
    from src.catalog.countries import normalize_country

    # Through the one conversion layer (0.09): the old `cc[:2].lower()` truncation corrupted legacy full-name values into
    # wrong codes ("china" -> "ch" = Switzerland); unrecognisable input is None.
    # A value that is no text (a damaged or forged file keeps a BLOB in a text column) is no country.
    for value in (source_country, article_country):
        if value and isinstance(value, str):
            return normalize_country(value)
    return None


def city_text(value) -> str | None:
    """A stored city as a mention may carry it: text of a sensible length, else none (it is copied onto every mention)."""
    return value if isinstance(value, str) and 0 < len(value) <= 200 else None


def source_city(source) -> str | None:
    """The city a mention carries: its source's, from the source's metadata row. ``None`` when it has none or cannot be read."""
    try:
        meta = source.source_metadata if source is not None else None
        return city_text(meta.city) if meta else None
    except Exception:  # noqa: BLE001 - metadata is optional
        return None


def _self_name_forms(source) -> set[str]:
    """Normalized forms of the article's OWN source identity.

    A keyword equal to one of these is the source naming ITSELF (header,
    footer, byline boilerplate — the field-report #4 finding: "The Moscow
    Times" ×213 as a keyword), not article content. The match is per-article:
    the same term mentioned by OTHER sources remains a real keyword, so
    coverage ABOUT an outlet is never suppressed. Exact full-form matches
    only — single shared words ("moscow", "times") are untouched.
    """
    forms: set[str] = set()
    if source is None:
        return forms
    name = " ".join((source.name or "").split()).casefold()
    if name:
        forms.add(name)
        toks = name.split()
        if len(toks) > 1 and toks[0] in _LEADING_ARTICLES:
            forms.add(" ".join(toks[1:]))
    domain = (source.domain or "").casefold().strip()
    if domain:
        label = domain.removeprefix("www.").split(":", 1)[0]
        forms.add(label)
        parts = label.split(".")
        if len(parts) >= 2 and parts[-2]:
            forms.add(parts[-2])  # the registrable label: "themoscowtimes"
    return {f for f in forms if len(f) >= 3}


# One article yields ~100 distinct terms (measured; the audit reads ~92), so a single
# IN (...) covers a whole article comfortably. The chunk exists only so the query can
# never outgrow SQLite's bound-parameter limit if a caller ever passes a larger set.
_KEYWORD_PREFETCH_CHUNK = 500


def _prefetch_keywords(
    session: Session, normalized: Iterable[str], *, language: str | None = None
) -> dict[str, Keyword]:
    """Resolve many normalized terms to their ``Keyword`` rows in ONE query.

    THE COST THIS REMOVES IS MEASURED, not read: a warm apply (the field shape --
    the vocabulary already stored) emitted **98 statements for one article, 81 of
    them this lookup**, one per kept term, each a separate round trip into
    ``idx_keyword_normalized_term`` on an 11 M-row table. Batching them is the whole
    of the audit's "batched keyword lookups per article" (§9.2 item 4).

    Returns ``{normalized_term: Keyword}`` for the terms that EXIST. A term absent
    from the mapping is absent from the store, and :func:`_get_or_create_keyword`
    creates it and writes it back into the same mapping -- so two ExtractedTerm
    objects sharing a normalized form still resolve to ONE keyword, exactly as the
    per-term lookup did. (They still produce two mention rows and still collide on
    the unique ``(keyword_id, article_id)`` index; that contract is pinned by
    tests/test_bulk_mention_insert.py and deliberately unchanged here.)

    WHICH ROW, WHEN SEVERAL SHARE A TERM: THE LOWEST ID, and it is a ruling, not a
    taste. ``keywords.normalized_term`` is deliberately NOT unique -- the restore merge
    keys a keyword on its term AND its language, so every multilingual merge leaves
    rows that share a term -- while this lookup is by term alone. The 2026-07-29
    keyword-cache ruling (ruling 5, ``OPEN_QUEUE.md``) required a "deterministic
    ``MIN(id)`` tie-break for duplicate ``normalized_term``", the same convention the
    merge's ``map_keywords`` uses.

    THIS FUNCTION BROKE IT WHEN IT WAS WRITTEN (PR 4, #1168), and the docstring above
    claimed "exactly as the per-term lookup did". It assigned every row of the result
    into the dict, so the LAST row won; SQLite hands back an equal-key range in rowid
    order, so the last row is the HIGHEST id. Measured on three rows sharing a term:
    the per-term lookup answered id 1, this function answered id 3. From that merge
    until this fix, an article indexed on a merged corpus attached a shared term's
    mentions to a different row than every article indexed before it, splitting the
    term's counts across two rows with nothing failing. Caught while designing R24,
    whose carried rows must resolve exactly as a local re-index would.

    The minimum is taken HERE, in Python, rather than with ``ORDER BY id`` in the
    query: over ~100 rows it costs nothing, and it keeps the answer independent of
    whatever plan SQLite picks for ``IN (...) ORDER BY`` on an 11 M-row table.
    """
    out: dict[str, Keyword] = {}
    uniq = list(dict.fromkeys(n for n in normalized if n))
    for i in range(0, len(uniq), _KEYWORD_PREFETCH_CHUNK):
        chunk = uniq[i : i + _KEYWORD_PREFETCH_CHUNK]
        for kw in session.query(Keyword).filter(Keyword.normalized_term.in_(chunk)).all():
            if not _keyword_takes_language(kw, language):
                continue
            held = out.get(kw.normalized_term)
            if held is None or kw.id < held.id:
                out[kw.normalized_term] = kw
    return out



class _KeywordRef:
    """The three columns of a stored keyword the writer needs (row 434): its id for the mention rows, its term for the
    write-back, and ``is_entity`` for the upgrade. :func:`_prefetch_keyword_rows` reads these as plain values, so the
    writer never builds (and the next commit never expires) an ORM object per term."""

    __slots__ = ("id", "normalized_term", "is_entity")

    def __init__(self, id: int, normalized_term: str, is_entity: bool) -> None:
        self.id = id
        self.normalized_term = normalized_term
        self.is_entity = is_entity


def _prefetch_keyword_rows(
    session: Session, normalized: Iterable[str], *, language: str | None = None
) -> dict[str, _KeywordRef]:
    """:func:`_prefetch_keywords` read as columns instead of ``Keyword`` objects (row 434), for ``index_article``.

    THE COST: on the drain writer the ORM version built and tracked one ``Keyword`` per kept term (about 100 an article)
    and the batch commit then expired every one of them; lane F's row 433 profile put it at 34% of the writer on a young
    corpus. The SAME query, the SAME language rule (:func:`keyword_language_takes` on the row's stored language) and the
    SAME lowest-id choice; only the shape of the answer changes. An entity upgrade of a row found here is written by
    :func:`_get_or_create_keyword_impl` as one ORM-enabled UPDATE instead of a dirty attribute, so the database holds it
    at once and the next article's read sees it, as the next article's ORM read used to see the in-memory object.
    """
    out: dict[str, _KeywordRef] = {}
    uniq = list(dict.fromkeys(n for n in normalized if n))
    for i in range(0, len(uniq), _KEYWORD_PREFETCH_CHUNK):
        chunk = uniq[i : i + _KEYWORD_PREFETCH_CHUNK]
        for kid, term, row_lang, is_ent in session.execute(
            select(Keyword.id, Keyword.normalized_term, Keyword.language, Keyword.is_entity).where(
                Keyword.normalized_term.in_(chunk)
            )
        ):
            if not keyword_language_takes(row_lang, language):
                continue
            held = out.get(term)
            if held is None or kid < held.id:
                out[term] = _KeywordRef(int(kid), term, bool(is_ent))
    return out

def _keyword_takes_language(kw: Keyword, language: str | None) -> bool:
    """May a mention in ``language`` be filed under ``kw``? (R698 = RN2 (a), M11.)

    Keys are spelled language-agnostically, so English «errors» and Spanish «errores» both
    reduce to «error»; filing both under one row made the Q414 majority vote label English
    counts Spanish. A row whose recorded language is a DIFFERENT language therefore does not
    take the mention: the lowest-id row of the term in the mention's own language, or one
    with no language yet, does, and when there is none a new row is created in that
    language -- the term-and-language keying the restore merge already uses
    (``map_keywords``). An article whose language is unknown keeps the plain lowest-id rule:
    no language, no evidence of a mismatch. Old rows converge only after a re-index.
    """
    return keyword_language_takes(kw.language, language)


def keyword_language_takes(row_language: str | None, language: str | None) -> bool:
    """:func:`_keyword_takes_language` on plain values, so the restore carry
    (``src.backup.merge``) resolves a carried mention by the very same rule."""
    if not language:
        return True
    have = normalize_lang(row_language)
    return not have or have == normalize_lang(language)


# --------------------------------------------------------------------------- #
# WRITE ONLY WHAT CHANGED (the re-index drain, 2026-10-06; docs/audit/15, Lenovo's bundle).
#
# ``index_article`` used to delete every mention row of the article and insert them all
# again. A re-index with the current engine can write the SAME rows back (how many is what
# the drain's kept/updated counts now say), and on a 41 GB encrypted store each row is ten index entries moved through the page codec: the
# drain measured 2.1 articles/s (7,673 an hour) against 38/s on a plaintext sandbox.
# Now the article's rows are read once, compared with the rows the pass produces, and
# only the difference is written. The end state is the SAME set of (keyword, article)
# rows with the same payload as delete-then-insert; an unchanged row keeps its id and
# its created_at, a changed row keeps its id and is stamped now, a gone row is deleted,
# a new one inserted (so a brand-new article, which has no old rows, takes exactly the
# old insert).
#
# THE COMPARED COLUMNS are every stored column of the row except its identity (id,
# keyword_id, article_id) and its write time (created_at). They are read off the table
# definition, so a column added later is compared by default instead of silently ignored;
# tests/test_mention_diff_write.py pins the set so adding one is a decision, not an accident.
_MT = cast(Table, KeywordMention.__table__)  # the write table; Core statements below, one reference to the model
_MENTION_IDENTITY = ("id", "keyword_id", "article_id", "created_at")
_MENTION_PAYLOAD: tuple[str, ...] = tuple(
    c.name for c in _MT.columns if c.name not in _MENTION_IDENTITY
)

#: Variables per statement stay far under SQLite's limit of 32,766 (older builds 999).
_MENTION_ID_CHUNK = 500


def _read_mention_rows(session: Session, article_id: int) -> dict[int, tuple[int, dict]] | None:
    """The article's stored mention rows as ``{keyword_id: (row id, payload)}``, or ``None``
    when two rows share a keyword (the unique index forbids it; if a file somehow holds
    that, the caller takes the old delete-then-insert path rather than guess which to keep).
    """
    cols = [_MT.c[name] for name in _MENTION_PAYLOAD]
    out: dict[int, tuple[int, dict]] = {}
    for row in session.execute(
        select(_MT.c.id, _MT.c.keyword_id, *cols).where(_MT.c.article_id == article_id)
    ):
        if row[1] in out:
            return None
        out[row[1]] = (row[0], dict(zip(_MENTION_PAYLOAD, row[2:], strict=True)))
    return out


def articles_with_stored_mentions(session: Session, article_ids: list[int]) -> set[int]:
    """Which of ``article_ids`` have at least one stored mention row: ONE statement per ``_MENTION_ID_CHUNK`` ids, for the whole list.

    What ``ArticleBatch`` asks ONCE per flush instead of reading each new article's rows (``index_article(inserted_in_this_transaction=True)``
    takes the empty answer on the caller's word, and this is how the caller knows it is true). A just-inserted article has rows only when its
    id was handed out AGAIN while rows still carried it: something that ran with foreign keys off (a database tool; salvage's
    ``id_reuse_possible``) deleted the old article and left them. Those articles are indexed the old way, where the read and the diff replace
    the rows."""
    out: set[int] = set()
    for i in range(0, len(article_ids), _MENTION_ID_CHUNK):
        chunk = article_ids[i : i + _MENTION_ID_CHUNK]
        out.update(session.execute(select(_MT.c.article_id).where(_MT.c.article_id.in_(chunk)).distinct()).scalars())
    return out


def _write_mention_diff(
    session: Session,
    article_id: int,
    old_rows: dict[int, tuple[int, dict]] | None,
    new_rows: list[dict],
    *,
    now: datetime,
) -> dict[str, int]:
    """Make the article's mention rows equal ``new_rows``, writing only the difference.

    Returns ``{"kept", "updated", "removed", "added"}`` row counts. Runs inside the
    caller's transaction (it never commits), so an article's deletes, updates and inserts
    land together or not at all.
    """
    new_by_kw: dict[int, dict] = {}
    duplicate = False
    for row in new_rows:
        if row["keyword_id"] in new_by_kw:
            duplicate = True
            break
        new_by_kw[row["keyword_id"]] = row
    if old_rows is None or duplicate:
        # The legacy shape: replace the whole set (what every pass did before this).
        removed = 0
        if old_rows is None or old_rows:
            removed = getattr(session.execute(delete(_MT).where(_MT.c.article_id == article_id)), "rowcount", 0)
        if new_rows:
            session.execute(insert(_MT), new_rows)
        return {"kept": 0, "updated": 0, "removed": int(removed or 0), "added": len(new_rows)}

    kept = 0
    updates: list[dict] = []
    inserts: list[dict] = []
    for kid, row in new_by_kw.items():
        held = old_rows.get(kid)
        if held is None:
            inserts.append(row)
        elif all(held[1][c] == row[c] for c in _MENTION_PAYLOAD):
            kept += 1
        else:
            updates.append({"_rid": held[0], **{c: row[c] for c in _MENTION_PAYLOAD}, "created_at": now})
    gone = [rid for kid, (rid, _p) in old_rows.items() if kid not in new_by_kw]
    for i in range(0, len(gone), _MENTION_ID_CHUNK):
        session.execute(delete(_MT).where(_MT.c.id.in_(gone[i : i + _MENTION_ID_CHUNK])))
    if updates:
        session.execute(update(_MT).where(_MT.c.id == bindparam("_rid")), updates)
    if inserts:
        session.execute(insert(_MT), inserts)
    return {"kept": kept, "updated": len(updates), "removed": len(gone), "added": len(inserts)}


def _get_or_create_keyword(
    session: Session,
    t: ExtractedTerm,
    *,
    language: str | None,
    extractor: str,
    prefetched: dict[str, Keyword] | None = None,
    created: list[Keyword] | None = None,
) -> Keyword:
    """Get-or-create ONE keyword. ``prefetched`` is the only thing that changed.

    ``created`` (row 406; only with ``prefetched``): a new keyword is added to the session and appended to this list
    WITHOUT the flush that gives it its id and without its baseline tags; the caller flushes once for all of them and
    adds the tags after, in the list's order (see :func:`index_article`). Its id is then the one the per-keyword flush
    would have given it."""
    if created is not None and prefetched is None:
        raise ValueError("created needs prefetched: a deferred keyword must be found again by the next term")
    return cast(
        Keyword,
        _get_or_create_keyword_impl(
            session, t, language=language, extractor=extractor, prefetched=prefetched, created=created
        ),
    )


def _get_or_create_keyword_impl(
    session: Session,
    t: ExtractedTerm,
    *,
    language: str | None,
    extractor: str,
    prefetched: dict[str, Any] | None,
    created: list[Keyword] | None,
) -> Keyword | _KeywordRef:
    """The body of :func:`_get_or_create_keyword`, whose docstring it follows.

    ``prefetched`` may hold ``Keyword`` objects (:func:`_prefetch_keywords`) or :class:`_KeywordRef` values
    (:func:`_prefetch_keyword_rows`, row 434), and a keyword created here is written back as the ``Keyword`` it is.

    ``prefetched=None`` (the default) keeps the original per-term query verbatim, so
    every caller that does not pass it is byte-identical. When a caller HAS already
    resolved the article's terms in one query (:func:`_prefetch_keywords`), the map is
    consulted instead of the database, and a keyword created here is written BACK into
    it -- the map is the authority for the rest of that article, which is what makes a
    repeated normalized form resolve to one row without a second query.

    A keyword cannot exist in the store but be missing from a map built earlier in the
    same transaction: the only writer between the prefetch and here is this loop, and
    it writes back. The entity upgrade and the baseline tagging below are untouched.
    """
    if prefetched is None:
        # ``ORDER BY id`` states the lowest-id rule the prefetch also follows (see
        # :func:`_prefetch_keywords`). Before it, ``.first()`` returned the lowest id
        # only because SQLite walks an equal-key index range in rowid order -- true, but
        # an accident of the plan rather than a promise. The plan is unchanged: the
        # equality on ``idx_keyword_normalized_term`` already yields rowid order, so
        # SQLite answers it from the index with no sort (EXPLAIN QUERY PLAN, checked).
        kw = next(
            (
                row
                for row in session.query(Keyword)
                .filter_by(normalized_term=t.normalized)
                .order_by(Keyword.id)
                if _keyword_takes_language(row, language)
            ),
            None,
        )
    else:
        kw = prefetched.get(t.normalized)
    is_entity = t.kind != "term"
    if kw is None:
        kw = Keyword(
            term=t.term,
            normalized_term=t.normalized,
            language=language or None,  # unknown stays NULL, never silently "en" (audit 06)
            frequency=0,
            is_entity=is_entity,
            entity_type=(t.kind if is_entity else None),
            is_ngram=(" " in t.normalized),
            ngram_size=len(t.normalized.split()),
            extractor=extractor,
        )
        session.add(kw)
        if created is not None:
            created.append(kw)  # flushed, and tagged, by the caller (row 406)
        else:
            session.flush()  # assign id for the mention FK
            # Item AC: a curated baseline pre-tags a known keyword at creation time
            # (forward-only — existing keywords are not retroactively tagged here).
            # Each tag is a labelled assertion carrying its source provenance.
            for axis, tag in baseline_tags(language, t.normalized):
                session.add(KeywordTag(keyword_id=kw.id, axis=axis, tag=tag, source="baseline"))
        if prefetched is not None:
            prefetched[t.normalized] = kw
    elif is_entity and not kw.is_entity:
        # A term first seen lowercase, later recognised as an entity -> upgrade.
        if isinstance(kw, _KeywordRef):
            # Row 434: the same three columns, written now by one ORM-enabled UPDATE (the write gate's do_orm_execute
            # listener covers it, and its default synchronisation sets them on a Keyword this session already holds).
            session.execute(
                update(Keyword)
                .where(Keyword.id == kw.id)
                .values(is_entity=True, entity_type=t.kind, extractor=extractor)
            )
        else:
            kw.entity_type = t.kind
            kw.extractor = extractor
        kw.is_entity = True
    return kw


def tags_for_keyword(session: Session, normalized: str) -> dict[str, list[str]]:
    """All tags on a keyword, grouped by axis: ``{"type": [...], "topic": [...]}``.

    Read-only; labels only, never a score. Empty when the keyword is absent or
    untagged. (Item AC; the source provenance per tag is on the KeywordTag rows.)
    """
    kw = session.query(Keyword).filter_by(normalized_term=normalized).first()
    if kw is None:
        return {}
    out: dict[str, list[str]] = {}
    rows = (
        session.query(KeywordTag)
        .filter_by(keyword_id=kw.id)
        .order_by(KeywordTag.axis, KeywordTag.tag)
    )
    for row in rows:
        out.setdefault(row.axis, []).append(row.tag)
    return out


#: Keywords one chunk of the baseline-tag backfill reads (id, language and normalised term, nothing else). WHAT IT PROTECTS: the backfill is an
#: operator action with no bound, and reading the table as entities held every keyword of it at once: on 1,500,000 seeded keywords 33.8 s and
#: 2,951 MB of Python allocation (3,272 MB of resident growth) against 3.7 s and 12.5 MB as these columns in chunks. A chunk is the unit, not the
#: table's row count, which is the quantity nobody bounds: 20,000 rows of the widest shape the columns allow (a 10-character language and a
#: 255-character term) peak at 11.8-12.0 MB of Python allocation, about 600 B a row, whatever the table holds (the READ side: the new tags stay pending in the session until the one commit, autoflush being off, so memory still grows with the tags added, as it did). No clock decides where a chunk ends.
#: STATED LIMIT: the chunks are id-ordered with a cursor, so a keyword inserted with an id BELOW the cursor between two chunks is not seen until the
#: next run (idempotent, so the cost is one run). The app's own inserts take the next autoincrement id, always above every existing one; only an
#: insert with an explicit id (a merge import) can land below it.
_BASELINE_BACKFILL_CHUNK = 20_000


def backfill_baseline_tags(session: Session, *, limit: int | None = None) -> dict:
    """Apply curated baseline tags to EXISTING keywords (the retroactive pass).

    Forward-only tagging (at creation) only covers keywords created since the baseline
    shipped; this one-pass backfill tags the keywords already in the store, so the
    feature is not empty on a pre-existing corpus. Idempotent: a baseline tag already
    present (same keyword/axis/tag) is skipped. The existing-rows query runs ONLY for
    keywords that actually match the baseline (most do not), so it is cheap. Reads the
    same bundled baseline — never invents a tag; counts only, no score."""
    scanned = tagged_keywords = tags_added = 0
    after_id = 0
    if limit is not None and limit < 0:
        limit = None  # as before: ``q.limit(-1)`` is no limit in SQLite
    while True:
        take = min(_BASELINE_BACKFILL_CHUNK, limit - scanned) if limit else _BASELINE_BACKFILL_CHUNK
        if take <= 0:
            break
        # The three columns the match reads, one id-ordered chunk at a time: neither the entity nor the whole table (see the constant).
        chunk = (
            session.query(Keyword.id, Keyword.language, Keyword.normalized_term)
            .filter(Keyword.id > after_id)
            .order_by(Keyword.id)
            .limit(take)
            .all()
        )
        if not chunk:
            break
        after_id = int(chunk[-1][0])
        for kid, language, normalized_term in chunk:
            scanned += 1
            pairs = baseline_tags(language, normalized_term)
            if not pairs:
                continue
            existing = {
                (axis, tag)
                for axis, tag in session.query(KeywordTag.axis, KeywordTag.tag).filter_by(
                    keyword_id=kid, source="baseline"
                )
            }
            added = 0
            for axis, tag in pairs:
                if (axis, tag) not in existing:
                    session.add(KeywordTag(keyword_id=kid, axis=axis, tag=tag, source="baseline"))
                    added += 1
            if added:
                tagged_keywords += 1
                tags_added += added
        if len(chunk) < take:  # a short chunk is the end of the table: no read to learn it again
            break
    if tags_added:
        session.commit()
    return {"scanned": scanned, "tagged_keywords": tagged_keywords, "tags_added": tags_added}


def _apply_keyword_counter_deltas(
    session: Session, old_contrib: dict[int, int], new_contrib: dict[int, int]
) -> None:
    """Adjust ``Keyword.mention_count`` / ``article_count`` by ONE article's net change.

    ``old_contrib`` / ``new_contrib`` map ``keyword_id -> summed occurrence count``
    for, respectively, this article's mentions BEFORE and AFTER a re-index. Because
    there is exactly one ``KeywordMention`` row per (keyword, article) — the unique
    ``(keyword_id, article_id)`` index — a keyword's ``article_count`` changes by at
    most ±1 (present-after minus present-before) and its ``mention_count`` by
    (new occurrence count − old). This keeps the denormalised counters EXACT across
    ingest and re-index in O(keywords-in-this-article), never a corpus-wide recompute.

    The ``max(0, …)`` is a defensive floor — a counter must never display negative;
    correct maintenance never reaches it, and :func:`backfill_keyword_counters` is the
    authoritative repair (the drift tests assert counter == the live GROUP BY).
    """
    affected = set(old_contrib) | set(new_contrib)
    if not affected:
        return
    for kw in session.query(Keyword).filter(Keyword.id.in_(affected)).all():
        d_men = new_contrib.get(kw.id, 0) - old_contrib.get(kw.id, 0)
        d_art = (1 if kw.id in new_contrib else 0) - (1 if kw.id in old_contrib else 0)
        kw.mention_count = max(0, (kw.mention_count or 0) + d_men)
        kw.article_count = max(0, (kw.article_count or 0) + d_art)


def _stage_keyword_counter_deltas(
    staged: dict[int, list[int]], old_contrib: dict[int, int], new_contrib: dict[int, int]
) -> None:
    """Add ONE article's net counter change to a commit window's ``staged`` deltas (row 529), instead of writing it now.

    The same arithmetic as :func:`_apply_keyword_counter_deltas`, kept per keyword id as ``[mention delta, article
    delta]``; :func:`_write_staged_counter_deltas` writes the window's sum once, before the window commits. Pure."""
    for kid in set(old_contrib) | set(new_contrib):
        d_men = new_contrib.get(kid, 0) - old_contrib.get(kid, 0)
        d_art = (1 if kid in new_contrib else 0) - (1 if kid in old_contrib else 0)
        if d_men or d_art:
            held = staged.setdefault(kid, [0, 0])
            held[0] += d_men
            held[1] += d_art


#: Row 529: the most keywords a re-index batch stages counter deltas for before writing them early, inside the same
#: transaction. One entry is an int key and a two-int list, about 150 bytes with the dict slot, so the cap bounds the
#: staging at about 7.5 MB whatever the batch width or the articles' keyword counts.
STAGED_COUNTER_CAP = 50_000


def _write_staged_counter_deltas(session: Session, staged: dict[int, list[int]]) -> int:
    """Write a commit window's summed counter deltas (row 529): ONE executemany over the keywords table, in keyword id
    order, inside the window's transaction (it never commits). Returns the rows it asked to change.

    Per article the drain loaded every keyword the article touched as an ORM object, changed two attributes on each,
    and the unit of work wrote them back one UPDATE per keyword at the next flush (the savepoint that opens the
    when/where/who pass), about a hundred statements an article. A window's articles share most of their keywords, so
    the sum is far fewer rows, and the statement is one. The ``MAX(0, ...)`` is the same defensive floor, taken once on
    the window's sum: correct maintenance never reaches it, so the counters are the ones the article-by-article path
    writes. A keyword object this session already holds has its two counters expired, so nothing reads the old values
    from memory before the window's commit expires everything anyway."""
    rows = [{"_kid": kid, "_dm": d[0], "_da": d[1]} for kid, d in sorted(staged.items()) if d[0] or d[1]]
    if not rows:
        return 0
    kt = cast(Table, Keyword.__table__)
    session.execute(
        update(kt)
        .where(kt.c.id == bindparam("_kid"))
        .values(
            mention_count=func.max(0, func.coalesce(kt.c.mention_count, 0) + bindparam("_dm")),
            article_count=func.max(0, func.coalesce(kt.c.article_count, 0) + bindparam("_da")),
        ),
        rows,
    )
    # Decided from the identity key, never from ``obj.id``: after a commit an expired object's attribute read is a
    # refresh SELECT per held keyword, and on a row deleted since it raises.
    for state in list(session.identity_map.all_states()):
        key, obj = state.key, state.obj()
        if obj is not None and key is not None and key[0] is Keyword and key[1] and key[1][0] in staged:
            session.expire(obj, ["mention_count", "article_count"])
    return len(rows)


def _is_quarantined(session: Session, article: Article, inserted_in_this_transaction: bool) -> bool:
    """Whether ``article`` is quarantined right now (R101), unless the caller just inserted it, in which case the
    object's own value is the stored one. Answered from ``idx_article_quarantined`` alone: a primary-key read of
    ``quarantined`` would walk the row's overflow pages, since the column was added by ALTER after ``content``."""
    if inserted_in_this_transaction or article.id is None:
        return bool(article.quarantined)
    # INDEXED BY because the planner otherwise picks the primary key for ``id = ?`` (measured). A store still
    # missing the index (it is a HOT_INDEXES self-heal) fails the prepare, which leaves the transaction alone, and
    # takes the primary-key read instead.
    try:
        row = session.execute(
            text("SELECT 1 FROM articles INDEXED BY idx_article_quarantined WHERE quarantined IS 1 AND id = :a"),
            {"a": int(article.id)},
        ).first()
    except OperationalError:
        return bool(session.execute(select(Article.quarantined).where(Article.id == article.id)).scalar())
    return row is not None


def shift_keyword_counters_for_quarantine(
    session: Session, article_ids: Iterable[int], *, quarantined: bool
) -> dict:
    """Move ``Keyword.mention_count`` / ``article_count`` for articles whose quarantine stamp is changing (R101).

    ``quarantined=True``: the articles are being stamped, so their mentions leave the counters. ``False``: they
    are being un-stamped, so their mentions come back. Call it in the SAME transaction as the stamp, for the
    articles whose stamp really changes (an already-quarantined article stamped again must not be subtracted
    twice), after the write gate is held, and with the stamp not yet committed.

    Each article holds at most one mention row per keyword (the unique ``(keyword_id, article_id)`` index), so a
    keyword's ``article_count`` moves by the number of these articles that mention it and its ``mention_count`` by
    their summed occurrences. The ``max(0, ...)`` floor matches :func:`_apply_keyword_counter_deltas`;
    :func:`reconcile_keyword_counters` remains the authoritative repair. Returns a small tally."""
    ids = sorted({int(i) for i in article_ids})
    if not ids:
        return {"articles": 0, "keywords": 0}
    sign = -1 if quarantined else 1
    deltas: dict[int, list[int]] = {}
    for i in range(0, len(ids), _MENTION_ID_CHUNK):
        chunk = ids[i : i + _MENTION_ID_CHUNK]
        for kid, men, arts in session.execute(
            select(
                KeywordMentionRead.keyword_id,
                func.sum(KeywordMentionRead.count),
                func.count(func.distinct(KeywordMentionRead.article_id)),
            )
            .where(KeywordMentionRead.article_id.in_(chunk))
            .group_by(KeywordMentionRead.keyword_id)
        ):
            d = deltas.setdefault(int(kid), [0, 0])
            d[0] += int(men or 0)
            d[1] += int(arts or 0)
    kids = sorted(deltas)
    clamped = 0
    for i in range(0, len(kids), _MENTION_ID_CHUNK):
        for kw in session.query(Keyword).filter(Keyword.id.in_(kids[i : i + _MENTION_ID_CHUNK])).all():
            d_men, d_art = deltas[kw.id]
            men = (kw.mention_count or 0) + sign * d_men
            art = (kw.article_count or 0) + sign * d_art
            if men < 0 or art < 0:
                clamped += 1
            kw.mention_count = max(0, men)
            kw.article_count = max(0, art)
    if clamped:
        # A counter that would go negative was already off before this shift: the floor keeps it sane and the
        # budgeted reconcile repairs it. Said here so the drift is not silent.
        _LOG.warning("quarantine counter shift floored %d keyword counter(s) at zero; reconcile will repair", clamped)
    return {"articles": len(ids), "keywords": len(kids), "clamped": clamped}


def remove_deleted_articles_from_keyword_counters(session: Session, article_ids: Iterable[int]) -> dict:
    """Take the articles about to be DELETED out of ``Keyword.mention_count`` / ``article_count`` (row 429).

    Every path that deletes articles calls this in the SAME transaction as the delete, with the write gate held,
    BEFORE the delete is flushed (the mentions must still be there to be read). A quarantined article's mentions
    are already out of the counters (R101), so only the articles that are not quarantined are subtracted; the
    arithmetic is :func:`shift_keyword_counters_for_quarantine`'s. Without it a cascade delete moved the mentions
    and left the counters counting them until a whole sweep, and a sweep slice whose GROUP BY ran before such a
    delete could stamp the stale count without reading it again (the second case disclosed in
    :func:`_wrong_rows_under_the_gate`): with the counters moving inside the delete's transaction, the row
    disagrees with that GROUP BY and is read again under the gate. Returns the shift's tally."""
    ids = sorted({int(i) for i in article_ids})
    live: list[int] = []
    for i in range(0, len(ids), _MENTION_ID_CHUNK):
        chunk = ids[i : i + _MENTION_ID_CHUNK]
        live += [
            int(a)
            for (a,) in session.execute(
                select(Article.id).where(Article.id.in_(chunk), Article.quarantined.is_not(True))
            )
        ]
    return shift_keyword_counters_for_quarantine(session, live, quarantined=True)


def _resolve_known_language(article: Article, content: str) -> str | None:
    """The known/deduced language driving extraction + sentiment for one article.

    SECONDARY/DEDUCED language (field §2.6, maintainer ruling Q3): when the
    authoritative ``language`` (source/extractor) is absent, deduce it OFFLINE
    (confidence-gated, never a guess) and store it in ``detected_language``
    WITHOUT touching ``language``. The deduction mutates the ORM object, so it
    runs (and is visible) EXACTLY ONCE per article regardless of how many
    readers of that same object ask for its known language afterwards — e.g. a
    precompute step run BEFORE ``index_article`` itself (see
    :func:`reindex_articles`) sees and reuses the identical deduction, rather
    than the two silently disagreeing on which language drove extraction.

    A REFUTED TAG IS DROPPED FIRST (R699, cause 1). When the article's own letters are
    demonstrably not in the asserted language's script (Cyrillic text tagged ``en``, see
    :mod:`src.analytics.script_check`), the tag is wrong as a matter of counting, not of
    opinion, so it is cleared and the article goes through the same offline detection as
    one that arrived untagged: it gets a deduced language or stays honestly unknown. The
    cleared value is WRITTEN (not just ignored for this pass), because every reader that
    skips the body -- ``article_lang_map``, the language series, the search filter --
    reads the stored column and must agree with what extraction used. Runs at ingest and
    on every re-index, so an old row converges only when a re-index reaches it."""
    asserted = (article.language or "").strip()
    if asserted:
        from src.analytics.script_check import script_refutes

        if script_refutes(asserted, content):
            _LOG.info(
                "article %s: language tag %r refuted by its own script; re-deducing",
                getattr(article, "id", None),
                asserted,
            )
            article.language = None
            article.detected_language = None
    if not (article.language or "").strip() and not (
        getattr(article, "detected_language", None) or ""
    ).strip():
        from src.analytics.langdetect import detect_language

        deduced = detect_language(content)
        if deduced:
            article.detected_language = deduced
    return (
        (article.language or "").strip()
        or (getattr(article, "detected_language", None) or "").strip()
        or None
    )


#: Row 418: the article's derived columns go out through this Core table statement (``session.execute``, so the write
#: gate and the R827 recorder see it), keyed by a bound id; the SET list is the parameters' columns.
_ARTICLE_DERIVED_UPDATE = update(cast(Table, Article.__table__)).where(
    cast(Table, Article.__table__).c.id == bindparam("_article_id")
)


def _write_article_derived(session: Session, article: Article, values: dict[str, Any]) -> None:
    """Write ``values`` (column name to value) onto the article's row now, plus ``updated_at`` (its onupdate), and record
    them on ``article`` as its committed state (row 418).

    What the attribute assignments and the flush's UPDATE did, minus the unit of work: the row ends identical, the
    object reads the same values without a query, and the article is not left dirty for a later flush to write again.

    One difference, on a failure only: when a caller-owned savepoint around ``index_article`` (``ArticleBatch._index_one``)
    rolls back after this write, the row goes back but the object keeps these values until the next commit or rollback
    expires it, where the flushed ORM write would have been expired at once. The database is never wrong (the keys are not
    dirty, so nothing writes them back), and no caller reads them on that path."""
    from sqlalchemy.orm.attributes import set_committed_value

    values = {**values, "updated_at": datetime.now(UTC)}
    session.execute(_ARTICLE_DERIVED_UPDATE, {"_article_id": article.id, **values})
    for key, value in values.items():
        set_committed_value(article, key, value)


def _stamp_index_engine(
    session: Session, article: Article, extractor, *, certified: bool, inputs: str
) -> None:
    """Record which engine, on which inputs, produced this article's derived rows (R24).

    ``certified`` is True only when THIS pass rewrote every derived row the stamp
    vouches for -- the keywords, the mentions, sentiment, the top keyword AND the When
    x Where x Who rows. Then the stamp is this engine on these inputs, whatever it was.

    Otherwise the pass refreshed only part of the article (a keyword-only cleanup, or a
    When x Where x Who failure whose savepoint restored the previous rows), and the rest
    is whatever an earlier pass left. The stamp survives that only if the earlier pass
    was THIS engine on THESE inputs -- then every row is still that pass's output. Any
    other stamp is deleted: the article now mixes two passes' rows, and a stamp naming
    either would let a restore carry rows a re-index would not reproduce.

    Two statements, no read: an upsert when certified, a conditional delete when not.
    An identity that cannot be computed DELETES the stamp rather than failing the pass
    -- the stamp only ever makes a restore cheaper, so its absence costs a re-extraction
    and never a keyword."""
    from sqlalchemy import and_, delete, not_

    from src.database.models import ArticleIndexStamp

    try:
        from src.analytics.engine_identity import INDEXER_VERSION, accepted_engine_ids_and_record

        # R758: the canonical id is the one written; a stamp naming the pre-R758 Windows id of the SAME engine (same bytes, other file
        # names) still vouches for the earlier pass's rows, so the conditional delete below keeps it.
        accepted, record = accepted_engine_ids_and_record(extractor)
        current = accepted[0]
    except Exception as exc:  # noqa: BLE001 - an uncertified article is safe; a failed index is not
        log_failure(_LOG, "could not compute the engine identity; clearing the stamp", exc, level=logging.WARNING)
        session.execute(delete(ArticleIndexStamp).where(ArticleIndexStamp.article_id == article.id))
        return
    if certified:
        # R824 (row 405): the stage version beside the id, and no carry provenance -- these rows were extracted HERE, whatever an
        # earlier stamp said; the engine's readable components ride their own table, once per id.
        session.execute(
            _stamp_upsert(ArticleIndexStamp),
            {
                "article_id": article.id, "engine": current, "inputs": inputs, "stamped_at": datetime.now(UTC),
                "stage_version": INDEXER_VERSION, "carried_from_batch": None,
            },
        )
        _record_engine(session, current, "kw", record)
    else:
        session.execute(
            delete(ArticleIndexStamp).where(
                ArticleIndexStamp.article_id == article.id,
                not_(and_(ArticleIndexStamp.engine.in_(accepted), ArticleIndexStamp.inputs == inputs)),
            )
        )


def _stamp_www_engine(session: Session, article_id: int, *, raw_content, country) -> None:
    """Record which www engine, on which inputs, produced this article's places + entities (R415).

    An UPSERT and nothing else: the two stores land together inside one savepoint, so
    this is called only after that savepoint succeeded, and a pass whose savepoint
    failed leaves the previous stamp true of the previous rows (the savepoint put them
    back). An identity that cannot be computed writes nothing and clears the stamp --
    the stamp only ever makes a restore cheaper, so its absence costs a re-extraction
    and never a wrong row."""
    from sqlalchemy import delete

    from src.database.models import ArticleWwwStamp

    try:
        from src.analytics.engine_identity import (
            WWW_INDEXER_VERSION,
            www_engine_record,
            www_inputs_digest,
        )

        current, record = www_engine_record()
        inputs = www_inputs_digest(raw_content=raw_content, country=country)
    except Exception as exc:  # noqa: BLE001 - an uncertified article is safe; a failed index is not
        log_failure(_LOG, "could not compute the www identity; clearing the stamp", exc, level=logging.WARNING)
        session.execute(delete(ArticleWwwStamp).where(ArticleWwwStamp.article_id == article_id))
        return
    session.execute(
        _stamp_upsert(ArticleWwwStamp),
        {
            "article_id": article_id, "engine": current, "inputs": inputs, "stamped_at": datetime.now(UTC),
            "stage_version": WWW_INDEXER_VERSION, "carried_from_batch": None,
        },
    )
    _record_engine(session, current, "www", record)


def _record_engine(session: Session, engine: str, stage: str, components: str) -> None:
    """One ``index_engines`` row per engine id (R824, row 405): what the id is a hash of, so a later restore of this store can name the
    component that differs from its own engine. An insert that keeps an existing row, one primary-key probe per stamp; it writes inside
    the stamp's own transaction, so the row exists exactly when a stamp naming it does."""
    session.execute(
        _record_engine_insert(),
        {"engine": engine, "stage": stage, "components": components, "recorded_at": datetime.now(UTC)},
    )


_STAMP_COLUMNS = ("article_id", "engine", "inputs", "stamped_at", "stage_version", "carried_from_batch")

#: Row 418: the stamp upsert and the engine record as SQL text, written once. SQLAlchemy cannot cache a SQLite ``ON CONFLICT``
#: insert (it reports "no key"), so the construct these replace was compiled again for every article: about 0.5 ms per statement,
#: three per article. The text is exactly what that construct rendered with the SQLite dialect (``carried_from_batch`` bound None
#: there, NULL here); tests/test_apply_core_row418.py compares the two renderings and the rows each one stores.
_STAMP_UPSERT_SQL = (
    "INSERT INTO {table} (article_id, engine, inputs, stamped_at, stage_version, carried_from_batch) "
    "VALUES (:article_id, :engine, :inputs, :stamped_at, :stage_version, :carried_from_batch) "
    "ON CONFLICT (article_id) DO UPDATE SET engine = excluded.engine, inputs = excluded.inputs, "
    "stamped_at = excluded.stamped_at, stage_version = excluded.stage_version, carried_from_batch = NULL"
)
_ENGINE_RECORD_SQL = (
    "INSERT INTO index_engines (engine, stage, components, recorded_at) "
    "VALUES (:engine, :stage, :components, :recorded_at) ON CONFLICT (engine) DO NOTHING"
)


def _typed_text(sql: str, table: Table, names: Iterable[str]):
    """``sql`` as a text statement whose parameters keep their columns' types, so a datetime is stored exactly as the construct
    stored it. It runs through ``session.execute``, so the write gate and the R827 recorder see it."""
    return text(sql).bindparams(*(bindparam(name, type_=table.c[name].type) for name in names))


@functools.cache
def _stamp_upsert(model):
    """The stamp upsert for ``model`` (``ArticleIndexStamp`` or ``ArticleWwwStamp``), built once (row 418, the reason above
    :data:`_STAMP_UPSERT_SQL`)."""
    table = cast(Table, model.__table__)
    return _typed_text(_STAMP_UPSERT_SQL.format(table=table.name), table, _STAMP_COLUMNS)


@functools.cache
def _record_engine_insert():
    """``_record_engine``'s insert-or-keep, built once (row 418)."""
    from src.database.models import IndexEngine

    return _typed_text(_ENGINE_RECORD_SQL, cast(Table, IndexEngine.__table__), ("engine", "stage", "components", "recorded_at"))


def _index_article_www(
    session: Session,
    article: Article,
    *,
    commit: bool,
    precomputed_www: dict | None,
    timings: dict | None,
) -> dict:
    """The ``scope="www"`` pass (R415): places + entities ONLY, then the www stamp.

    Dates are not touched (they merge on their own path and the keyword stamp covers
    them); keywords, mentions, sentiment and counters are not touched either. Same
    savepoint discipline as the full pass: a swallowed extraction failure leaves the
    previous rows and the previous stamp, a lock error re-raises for the retry wrapper."""
    www = {"dates": 0, "places": 0, "entities_stored": 0}
    article_id = article.id
    raw_content, country = article.content, article.country
    try:
        from src.timemap.whostore import store_entities_for_article as _store_ents
        from src.timemap.whostore import store_places_for_article as _store_places

        _pw = precomputed_www or {}
        if "__www_error__" in _pw:
            _pw = {}
        _t_www = time.monotonic() if timings is not None else 0.0
        with session.begin_nested():
            www["places"] = _store_places(session, article, precomputed=_pw.get("places"))
            www["entities_stored"] = _store_ents(session, article, precomputed=_pw.get("entities"))
            _stamp_www_engine(session, article_id, raw_content=raw_content, country=country)
        if timings is not None:
            timings["www_s"] = timings.get("www_s", 0.0) + time.monotonic() - _t_www
    except Exception as exc:  # noqa: BLE001 - deductions are a bonus, never a blocker
        from src.database.write import is_locked_error

        if is_locked_error(exc):
            raise
        log_failure(_LOG, f"places/entities persistence failed for {article_id}", exc, level=logging.WARNING)
    if commit:
        session.commit()
    return {
        "article_id": article_id,
        "mentions": 0,
        "mentions_kept": 0,
        "mentions_updated": 0,
        "mentions_removed": 0,
        "mentions_added": 0,
        "entities": 0,
        "self_name_suppressed": 0,
        **www,
    }


@pins_form_for_each_call  # row 433: one read of the store's country form per article, not one per bound country
def index_article(
    session: Session,
    article: Article,
    *,
    extractor,
    country: str | None = None,
    city: str | None = None,
    scope: str = "full",
    commit: bool = True,
    content: str | None = None,
    precomputed_terms: list[ExtractedTerm] | None = None,
    precomputed_sentiment: tuple[float | None, str | None] | None = None,
    precomputed_www: dict | None = None,
    maintain_counters: bool = True,
    timings: dict | None = None,
    inserted_in_this_transaction: bool = False,
    staged_counters: dict[int, list[int]] | None = None,
    mentions_known_absent: bool = False,
) -> dict:
    """Extract + store mentions for one article (idempotent). Returns a small tally.

    ``timings`` is an optional OUT-parameter (default ``None``: nothing is measured):
    the seconds this call spent reading the article's old mention rows, writing the
    mention difference, on the when/where/who store and on the counter deltas, ADDED to
    whatever the dict already holds, so a drain can sum a window across articles. The
    tally gains ``mentions_kept`` / ``mentions_updated`` / ``mentions_removed`` /
    ``mentions_added`` (see ``_write_mention_diff``); ``mentions`` keeps meaning "rows
    the article now has".

    ``staged_counters`` (default ``None``: the counters are written now, as for every caller before): a batched
    re-index window's per-keyword deltas (row 529). The article's counter change is added to it instead of written,
    and the window writes the sum with :func:`_write_staged_counter_deltas` before it commits. Ignored when
    ``maintain_counters`` is off.

    ``mentions_known_absent`` (default ``False``: the rows are read): the caller asked the database, inside the write
    window it still holds, whether the article has any mention row, and it has none (row 529,
    :func:`articles_with_stored_mentions`). Only the read of the article's rows is skipped; everything else, the
    quarantine read included, is as for a re-index. A caller without that positive answer leaves it off.

    ``inserted_in_this_transaction`` (default ``False``: the article's mention rows are read, as for every
    caller before): the caller INSERTED this article in the transaction it is still inside (its flush gave
    the article its id, nothing has committed since) and KNOWS it has no mention rows, which turns the read of
    the article's stored mention rows into the empty answer without asking the database. A batched collect
    flush is the one such caller (``ArticleBatch``). The read was a statement per article inside the gate hold
    that returned nothing, and the hold is what every other writer waits behind.
    WHY THE ANSWER IS EMPTY: an id is new to the table, or it is the highest id handed out again after a
    delete (SQLite keeps no counter without AUTOINCREMENT, ``src/database/query.py``), and in that
    case the delete removed the old article's mention rows with it, because every pooled connection
    runs ``PRAGMA foreign_keys=ON`` (``src/database/session.py``) and the mention model's ``article_id``
    is ``ON DELETE CASCADE``. Nothing writes an article's mention rows before this call (this function
    is the one writer). THE ONE EXCEPTION is a row left behind by something that ran with foreign keys off
    (a database tool, salvage's ``id_reuse_possible``): the flag does NOT see it. Keywords that overlap
    meet the unique index ``(keyword_id, article_id)`` and fail loudly; keywords that do not would stay
    attached to the new article, silently. So the flag is the CALLER's claim and the caller checks it:
    ``ArticleBatch`` asks :func:`articles_with_stored_mentions` once per flush and leaves the flag off for
    an article it names, which is read and healed as before. A caller that cannot say all of that, or that
    is RE-indexing an article, leaves the flag off. Pinned by
    ``tests/test_index_article_inserted_in_transaction.py`` and ``tests/test_batch_inserted_in_transaction.py``.

    ``scope`` (keyword-engine Phase 1.2): ``"full"`` (default) recomputes keywords +
    when/where/who (dates/places/entities) + sentiment; ``"keywords"`` does the keyword
    pass ONLY and leaves the dates/places/entities + sentiment untouched — ≈⅔ less work
    for a keyword-only cleanup. The language deduction stays in BOTH (it picks the
    extraction stoplist + the keyword's analytic language). ``"www"`` (R415) re-extracts the
    places + entities ONLY and writes the www stamp (``article_www_stamps``); it touches no
    keyword, date, sentiment or counter.

    ``commit`` (keyword-engine Phase 1.3, COLLECTOR_WRITER_BATCHING.md): ``True``
    (default) commits this article's work — byte-identical to every existing caller.
    ``False`` leaves the mentions + counter deltas (+ when/where/who) PENDING in the
    session so a caller can batch several articles into ONE commit (one fsync). Because
    the counter deltas accumulate read-your-own-writes within a single transaction, a
    batched commit equals the sum of the per-article commits exactly. A batching caller
    MUST provide the proven rollback-then-redo-per-article fallback on a commit failure
    (see :func:`reindex_all_batch`) so a collision/lock never drops a batch-mate.

    ``content`` (restore-merge re-index perf, 2026-07-19): defaults ``None`` — the
    article's content is decompressed here via ``article.get_content()``, exactly as
    before. A caller that already holds the decompressed text (the same precompute
    step below) passes it in to skip a redundant decompression.

    ``precomputed_terms`` / ``precomputed_sentiment`` (same date): both default
    ``None`` — BYTE-IDENTICAL to every existing caller, which still computes them
    here via ``extractor.extract``/``score_article``. A caller that has ALREADY
    computed them (see :mod:`src.analytics.reindex_parallel`, which runs those two
    DB-free steps across a process pool) passes them in to skip the redundant
    recompute; everything else (old-contribution accounting, the mention-row diff write,
    counter deltas, when/where/who, commit) is unchanged and still runs HERE, in this
    session, serially — only the CPU-bound text extraction itself may have happened
    elsewhere."""
    if scope == "www":
        return _index_article_www(
            session, article, commit=commit, precomputed_www=precomputed_www, timings=timings
        )
    if content is None:
        content = article.get_content() if hasattr(article, "get_content") else (article.content or "")

    known_lang = _resolve_known_language(article, content)

    # Sentiment at ingest (language-aware, honest): VADER scores ENGLISH articles
    # and stores the result on the article; every other language stays NULL — never
    # a fabricated neutral. Runs on the one per-article hook, so ingest / re-index /
    # backfill all populate the (previously dead) sentiment columns. Skipped in the
    # keyword-only scope (a keyword cleanup leaves sentiment untouched).
    #
    # D45 (d): computed HERE but ASSIGNED beside top_keyword_* below. Assigning it at
    # this point made the first query of the pass autoflush an UPDATE of the article row,
    # and the top keyword + attempt stamp then issued a second one: two statements (and two
    # rewrites of the row's index entries) for what is one change. Nothing between the two
    # places reads the sentiment columns.
    sentiment_result: tuple[float | None, str | None] | None = None
    if scope != "keywords":
        if precomputed_sentiment is not None:
            sentiment_result = precomputed_sentiment
        else:
            from src.analytics.sentiment import score_article

            sentiment_result = score_article(content, known_lang)

    if precomputed_terms is not None:
        terms = precomputed_terms
    else:
        terms = extractor.extract(
            content or "",
            title=article.title or "",
            language=known_lang or "en",  # extractor needs SOME stoplist; "en" here is
            # an extraction working assumption, never stored as the keyword's language.
        )

    observed = article.published_at or article.created_at
    observed_on = observed.date() if observed else None
    # Where the mention was published FROM. A caller that has the source at hand passes both; every other one (a re-index, the
    # backfill, the law and Wikipedia corpora) gets the same two values from the article's source here.
    src = getattr(article, "source", None)
    cc = mention_country(country or (src.country if src is not None else None), article.country)
    if city is None:
        city = source_city(src)
    # The one place the mention language is decided, so every row of one pass agrees.
    mention_language = normalize_lang(known_lang) or None

    # Capture this article's PRIOR contribution to the denormalised keyword
    # counters BEFORE replacing its mentions, so mention_count / article_count stay
    # EXACT across a re-index (idempotent). One indexed scan over this article's
    # rows (ix_mention_article) — bounded by the article's keyword count.
    # R22: when the caller is NOT maintaining counters this read is pure waste -- it
    # feeds _apply_keyword_counter_deltas and nothing else, so a deferred drain skips a
    # whole indexed scan of keyword_mentions per article on top of the updates.
    #
    # The same read serves the diff write below (which rows to keep, update, remove), so
    # the rows are read ONCE for both, whether or not the counters are maintained.
    #
    # The write window is taken BEFORE that read: the diff writes by row id, so a row another
    # writer (a keyword fold, a cleanup re-index, a re-poll, an orphan prune) removed or merged
    # between a read and the first write would be updated for nothing or inserted twice. A
    # no-op when the session is not gated (a test's, or the gate switched off). From here to
    # the commit this article's work (the read, the name forms, the keyword prefetch and the
    # row building as well as the writes) runs inside the window: it is held a little longer
    # per article so that no other writer can slip between what was read and what is written.
    from src.database.writer import hold_write_window

    hold_write_window(session)  # its wait for the window is not read time
    _t_read = time.monotonic() if timings is not None else 0.0
    # ``{}`` and not ``None``: ``None`` is "two rows share a keyword", the legacy delete-then-insert shape.
    old_rows = {} if inserted_in_this_transaction or mentions_known_absent else _read_mention_rows(session, article.id)
    # R101: a quarantined article contributes NOTHING to the keyword counters, before or after this pass, so
    # its re-index moves none of them (its mention rows are still written: quarantine is reversible, and
    # un-quarantining adds them back through ``shift_keyword_counters_for_quarantine``). Read from the
    # database inside the write window, not from the ORM object, so a stamp that landed after the caller
    # loaded the article is seen; an article inserted in this transaction has no stamp to miss.
    if maintain_counters and _is_quarantined(session, article, inserted_in_this_transaction):
        maintain_counters = False
    old_contrib: dict[int, int] = {}
    if maintain_counters:
        if old_rows is None:  # two rows for one keyword: sum them, as the old read did
            for kid, cnt in session.execute(
                select(_MT.c.keyword_id, _MT.c.count).where(_MT.c.article_id == article.id)
            ):
                old_contrib[kid] = old_contrib.get(kid, 0) + int(cnt or 0)
        else:
            for kid, (_rid, payload) in old_rows.items():
                old_contrib[kid] = int(payload["count"] or 0)
    if timings is not None:
        timings["mentions_read_s"] = timings.get("mentions_read_s", 0.0) + time.monotonic() - _t_read

    # Source self-names are boilerplate, not content (maintainer-ruled rule,
    # NOT a stoplist — see _self_name_forms; re-indexing applies it
    # retroactively because index_article replaces an article's mentions).
    self_forms = _self_name_forms(getattr(article, "source", None))

    # C13 (2026-07-24 throughput brief, A3): resolve every kept term's keyword
    # id first (get-or-create, UNCHANGED — same lookups, same KeywordTag/
    # entity-upgrade semantics as before), then write every mention row in ONE
    # bulk Core INSERT below instead of N individually ORM-tracked adds. The
    # counter accounting (new_contrib) is byte-identical to the pre-C13 loop;
    # only HOW the rows reach the DB changes.
    written = 0
    self_suppressed = 0
    new_contrib: dict[int, int] = {}
    mention_rows: list[dict] = []
    mentions_created_at = datetime.now(UTC)
    # PR 4 (audit §9.2 item 4, "batched keyword lookups per article"): resolve every
    # kept term in ONE query instead of one round trip per term. Measured before the
    # change: 81 of the 98 statements a warm apply emitted for a single article were
    # this lookup. The suppression filter is applied HERE as well as in the loop so a
    # self-name never reaches the IN (...) -- the prefetch must ask for exactly the
    # terms the loop will keep, or it would both widen the query and warm rows the
    # article has no business touching.
    # Row 434: read as columns, not Keyword objects (:func:`_prefetch_keyword_rows`); the same rows are chosen.
    prefetched: dict[str, Any] = _prefetch_keyword_rows(
        session,
        (t.normalized for t in terms if t.normalized.casefold() not in self_forms),
        language=known_lang,
    )
    # Row 406: the keywords this article creates are inserted in ONE flush after the loop rather than one flush each (a
    # flush per new keyword was 29 of 45 s of the single writer's time on a first pass, measured). The ids come out
    # the same: the unit of work inserts one mapper's new rows in the order they were added, which is the order the
    # per-keyword flushes used, and an entity upgrade of a keyword created earlier in this article is applied to the
    # same pending object either way. The baseline tags follow in the same order once the ids exist.
    created: list[Keyword] = []
    resolved: list[tuple[ExtractedTerm, Keyword | _KeywordRef]] = []
    for t in terms:
        # Case-insensitive: _self_name_forms is casefolded, but the entity
        # detector keeps acronyms UPPERCASE (2026-06-16 ruling), so a source
        # whose name shows up all-caps in its own chrome ("Correctiv" ->
        # CORRECTIV) would otherwise dodge suppression and leak (keyword log
        # 2026-06-17). Full-form match only, so single shared words are untouched.
        if t.normalized.casefold() in self_forms:
            self_suppressed += 1
            continue
        kw = _get_or_create_keyword_impl(
            session, t, language=known_lang, extractor=extractor.name, prefetched=prefetched, created=created
        )
        resolved.append((t, kw))
    if created:
        session.flush()  # one INSERT for every keyword this article made: their ids for the mention rows
        for kw in created:
            for axis, tag in baseline_tags(known_lang, kw.normalized_term):
                session.add(KeywordTag(keyword_id=kw.id, axis=axis, tag=tag, source="baseline"))
    for t, kw in resolved:
        mention_rows.append(
            {
                "keyword_id": kw.id,
                "article_id": article.id,
                "count": t.count,
                "first_offset": t.first_offset,
                "observed_on": observed_on,
                "country": cc,
                "city": city,
                # Q414 = a: the ARTICLE's language, normalised, on every mention it
                # produced. Normalised here rather than at the readers, so the majority
                # derivation counts one spelling per language instead of three
                # (`en`/`en-US`/`en_us` -- the recorded language-equilibrium defect).
                # An article with no known language writes NULL: never measured, which
                # the majority derivation skips rather than counting as a vote.
                "language": mention_language,
                "source_id": article.source_id,  # denormalised (like observed_on/country)
                "extractor": extractor.name,
                "created_at": mentions_created_at,
            }
        )
        # One mention row per (keyword, article): accumulate the new occurrence
        # count so article_count moves by exactly +/-1 per keyword (see
        # _apply_keyword_counter_deltas).
        new_contrib[kw.id] = new_contrib.get(kw.id, 0) + int(t.count)
        written += 1

    # Idempotent re-index: the article's rows become exactly ``mention_rows`` -- by writing
    # only the difference (_write_mention_diff), through ORM-enabled bulk statements the
    # write-gate's do_orm_execute listener already covers (it fires for
    # session.execute(insert()/update()/delete())).
    _t_write = time.monotonic() if timings is not None else 0.0
    diff = _write_mention_diff(session, article.id, old_rows, mention_rows, now=mentions_created_at)
    if timings is not None:
        timings["mentions_write_s"] = timings.get("mentions_write_s", 0.0) + time.monotonic() - _t_write

    # THE ARTICLE'S OWN TOP KEYWORD (rulings 23/38/39). Pure arithmetic over the map we
    # just built -- no query, no second pass, and no chance of disagreeing with the
    # mention rows, because it is derived from the very numbers that produced them.
    # Written in BOTH scopes: the top keyword is a keyword fact, so a keyword-only
    # cleanup must refresh it too or the column would silently describe a previous
    # extractor generation. Set unconditionally (never `or`-guarded): an article whose
    # keywords were all suppressed this pass must go BACK to NULL rather than keep a
    # stale top keyword that no mention row supports any more.
    derived: dict[str, Any] = {}
    if sentiment_result is not None:
        derived["sentiment_score"], derived["sentiment_label"] = sentiment_result
    (
        derived["top_keyword_id"],
        derived["top_keyword_count"],
        derived["top_keyword_tied_n"],
    ) = top_keyword_of(new_contrib)

    # THE ATTEMPT RECORD (PRH-01). Stamped on EVERY scope, including the keyword-only
    # cleanup, because a keyword-only pass is still a keyword-indexing attempt and the
    # backfill queue selects on keyword mentions. It records that the pass RAN -- never
    # that it found anything: an article carrying a stamp and no mentions was examined
    # and yielded nothing, which is a different fact from "never examined" and is the
    # whole distinction that lets backfill_corpus make forward progress.
    #
    # Assigned HERE, beside top_keyword_*, and deliberately before the when/where/who
    # savepoint below: begin_nested() autoflushes pending state before opening the
    # SAVEPOINT, so this UPDATE lands outside it and a WWW-pass rollback cannot undo the
    # record of a keyword pass that did in fact complete. Verified, not assumed --
    # tests/test_backfill_cursor.py drives a failing WWW store and asserts the stamp
    # survives.
    #
    # Row 418: written by ONE statement here rather than by the unit of work at the next flush -- the same columns, the
    # same transaction, and still outside the savepoint (it runs before it). ``updated_at`` is the column's own
    # onupdate, stated so the object can be told; the object then holds the stored values as committed state, exactly
    # as after the flush, so nothing is pending and nothing is read back.
    derived["keyword_indexed_at"] = datetime.now(UTC)
    _write_article_derived(session, article, derived)

    # Keep the denormalised counters exact for THIS article's net change.
    #
    # R22 (audit §9.2 item 4): an EXCLUSIVE drain may skip this and reconcile once at the
    # end, which is the only way to stop relocating ~100 entries per article in the
    # mention-count index (mention_count LEADS idx_keyword_counter_freshness, so every
    # one of these updates moves its row in an 11 M-entry B-tree). The skip is only
    # honest while src.analytics.counter_deferral's DURABLE marker is open -- the
    # envelope reads Keyword.last_reconciled_at, which this skip does not touch, so
    # without that marker a corpus reconciled an hour ago would report `exact` over
    # counters that are drifting right now. reindex_articles owns opening it.
    _t_cnt = time.monotonic() if timings is not None else 0.0
    if maintain_counters and staged_counters is not None:
        # Row 529: a batched drain window writes the counters once for all its articles, before it commits.
        _stage_keyword_counter_deltas(staged_counters, old_contrib, new_contrib)
    elif maintain_counters:
        _apply_keyword_counter_deltas(session, old_contrib, new_contrib)
    if timings is not None:
        timings["counters_s"] = timings.get("counters_s", 0.0) + time.monotonic() - _t_cnt

    # When x Where x Who at ingest (T12, CONFIRMED GO): persist the deduced
    # dates/places/entities WITH the keyword pass — one hook, so every path
    # that indexes (live ingest, re-index, backfill) anchors them. Lexical
    # and bounded; failures must never abort the keyword indexing.
    www = {"dates": 0, "places": 0, "entities_stored": 0}
    # Capture BEFORE the try block: a flush failure inside it expires every ORM
    # object in the session (SQLAlchemy's default post-rollback behaviour), so
    # re-touching `article.id` from the except handler below would itself need a
    # fresh query against a transaction that may no longer be usable -- exactly
    # the "Can't operate on closed transaction" cascade from the field report
    # below. `article.id` is safe to read now: it was already resolved earlier
    # in this same call (the keyword-mention inserts above reference it).
    article_id = article.id
    # Whether THIS pass rewrote the When x Where x Who rows. False on the keyword-only
    # scope (it never touches them) and on a swallowed failure below (the savepoint put
    # the PREVIOUS rows back). Read by the engine stamp at the end, which may only
    # certify rows this pass actually produced.
    www_rewritten = scope != "keywords"
    try:
        if scope != "keywords":  # keyword-only cleanup skips the when/where/who passes
            from src.timemap.datestore import store_for_article as _store_dates
            from src.timemap.whostore import (
                store_entities_for_article as _store_ents,
            )
            from src.timemap.whostore import (
                store_places_for_article as _store_places,
            )

            # Isolated in its OWN savepoint (field bug 2026-07-15): a flush failure
            # here -- e.g. an unrelated pending row elsewhere in the session
            # autoflushing into a UNIQUE collision (seen with a law-tracking
            # revision racing a large corpus import) -- used to leave the
            # session's transaction marked "needs rollback" even though this
            # function's except below caught the Python exception. Every later
            # operation on the SAME session then raised a cascading
            # PendingRollbackError, burying the real cause under confusing
            # secondary tracebacks. A savepoint lets a WWW-pass failure roll back
            # on its own without touching the keyword mentions already added
            # above in this same transaction.
            # ``precomputed_www`` (2026-07-30): the EXTRACTION half, already done in a
            # worker process. Only the STORE half runs here -- savepoint, live-session
            # error handling, the diff write -- which is where it belongs and
            # which is cheap. A missing key means "not precomputed" and the store
            # extracts inline exactly as before; that is deliberately NOT the same as
            # "nothing found", so a partial precompute degrades to correct-and-slower,
            # never to silently-empty.
            # A precompute that FAILED hands back a marker, not silence: fall back to
            # inline extraction (correct, slower) and let the failure be countable
            # rather than invisible.
            _pw = precomputed_www or {}
            if "__www_error__" in _pw:
                _pw = {}
            _t_www = time.monotonic() if timings is not None else 0.0
            with session.begin_nested():
                www["dates"] = _store_dates(session, article, precomputed=_pw.get("dates"))
                www["places"] = _store_places(session, article, precomputed=_pw.get("places"))
                www["entities_stored"] = _store_ents(
                    session, article, precomputed=_pw.get("entities")
                )
                # R415: the www stamp rides the SAME savepoint as the rows it certifies.
                _stamp_www_engine(
                    session, article_id, raw_content=article.content, country=article.country
                )
            if timings is not None:
                timings["www_s"] = timings.get("www_s", 0.0) + time.monotonic() - _t_www
    except Exception as exc:  # noqa: BLE001 - deductions are a bonus, never a blocker
        # A transient 'database is locked' here must NOT be swallowed: doing so
        # leaves the session in a failed-flush state, so the line-below commit
        # then raises "transaction has been rolled back ... Original exception was:
        # database is locked" and the WHOLE article's keyword+WWW indexing is lost
        # (field log 2026-06-17 scheduler rollback). Re-raise lock errors so the
        # caller's run_write_with_retry rolls back and re-runs this idempotent
        # index instead of dropping data. Genuine extraction bugs stay swallowed
        # (a bad date parse must never cost the article its keywords) -- the
        # savepoint above already rolled itself back, so the session is healthy
        # again by the time we get here.
        from src.database.write import is_locked_error

        if is_locked_error(exc):
            raise
        log_failure(_LOG, f"when/where/who persistence failed for {article_id}", exc, level=logging.WARNING)
        www_rewritten = False
    from src.analytics.engine_identity import date_part, index_inputs_digest

    _stamp_index_engine(
        session,
        article,
        extractor,
        certified=www_rewritten,
        inputs=index_inputs_digest(
            text=content,
            raw_content=article.content,
            title=article.title,
            language=article.language,
            detected_language=getattr(article, "detected_language", None),
            observed=date_part(observed),
            country=article.country,
            self_forms=self_forms,
        ),
    )
    # Counted for the task manager when this transaction commits (R1256): one call per article.
    names = int(www["places"] or 0) + int(www["entities_stored"] or 0) if www_rewritten else 0  # a failure above took its rows back
    live_stats.stage(session, articles_analysed=1, keywords_new=len(created), names_found=names)
    if commit:
        session.commit()
    return {
        "article_id": article.id,
        "mentions": written,
        "mentions_kept": diff["kept"],
        "mentions_updated": diff["updated"],
        "mentions_removed": diff["removed"],
        "mentions_added": diff["added"],
        "entities": sum(1 for t in terms if t.kind != "term"),
        "self_name_suppressed": self_suppressed,
        **www,
    }


def _unindexed_query(session: Session):
    indexed = session.query(KeywordMention.article_id).distinct()
    # A stand-in article (the place-holder a salvage copy writes at a lost id) has no text: indexing it would find no terms and stamp an attempt on a
    # row that is not an article, and it is never waiting to be indexed.
    return session.query(Article).filter(~Article.id.in_(indexed), not_a_stand_in_article_id(Article.id))


def _mark_index_attempt(session: Session, article_id: int) -> None:
    """Record that the keyword pass RAN for ``article_id`` after it FAILED.

    The success path stamps inside :func:`index_article`, but that stamp dies with the
    ``session.rollback()`` a failure requires -- so an article that raises every time
    would keep a NULL marker, keep sorting first, and wedge the queue exactly as a
    zero-term article did before this column existed. The wedge would simply have moved
    from "yields nothing" to "always fails".

    Best-effort and isolated: if even this write cannot land, the batch carries on. A
    lost attempt record costs one wasted retry, never data.
    """
    try:
        session.query(Article).filter(Article.id == article_id).update(
            {Article.keyword_indexed_at: datetime.now(UTC)}, synchronize_session=False
        )
        session.commit()
    except Exception as exc:  # noqa: BLE001 - the marker is bookkeeping, never the work
        session.rollback()
        log_failure(_LOG, f"could not record the index attempt for {article_id}", exc, level=logging.WARNING)


def backfill_corpus(session: Session, *, extractor, limit: int | None = 200, should_stop=None) -> dict:
    """Index articles that have no mentions yet, up to ``limit``. Returns progress.

    LEAST-RECENTLY-ATTEMPTED, NOT LOWEST-ID (PRH-01, live-reproduced in
    ``scripts/analysis/repro_backfill_wedge.py``). "Unindexed" here means "has no
    KeywordMention row", and an article can legitimately have none: an empty or
    whitespace body, text that is all stopwords, a body killed by self-name suppression.
    Such an article never leaves the set, so ordering by id alone re-selected the SAME
    lowest-id duds on every call forever and nothing behind them was ever reached --
    four passes over a seven-article fixture indexed the same four duds every time and
    left the three real articles with zero mentions. Once enough duds fill one
    ``limit``-sized window the queue is wedged permanently.

    So the order is ``keyword_indexed_at`` ASC NULLS FIRST, id ASC: an article the pass
    has NEVER attempted sorts ahead of every article it has already examined, and among
    already-examined ones the oldest attempt goes first. A dud is therefore retried
    occasionally -- a stoplist change or a new extractor generation can genuinely turn
    one into a real article, so refusing to ever look again would be its own kind of
    wrong -- but it can never again BLOCK an article that has not been looked at at all.
    This is the 2026-07-23 qualification livelock and its repair, one subsystem over.

    THE COUNTS ARE FOUR DIFFERENT FACTS, so they are reported as four:

    * ``indexed`` -- articles ATTEMPTED. Kept under its original name and meaning so no
      existing caller silently changes behaviour.
    * ``newly_indexed`` -- articles that actually GAINED mentions. This is the progress
      number; ``indexed`` never was one, which is why a caller breaking on
      ``indexed == 0`` could not detect the wedge it was sitting in.
    * ``no_terms`` -- attempted and yielded nothing. A real verdict, not a failure.
    * ``failed`` -- attempted and raised.

    and the backlog is reported twice for the same reason: ``remaining`` is articles with
    no mentions (unchanged), while ``never_attempted`` is the subset the pass has never
    examined. Only the second is a backlog a reader can act on, and only the second can
    reach zero on a corpus that contains any un-indexable article at all.
    """
    q = _unindexed_query(session).order_by(
        Article.keyword_indexed_at.asc().nullsfirst(), Article.id.asc()
    )
    if limit:
        q = q.limit(limit)
    articles = q.all()

    attempted = newly_indexed = no_terms = failed = 0
    for art in articles:
        if should_stop is not None and should_stop():
            # R689 (1): a stop is honoured between ARTICLES, not after the whole batch (each article commits on its own, so
            # nothing is half-written); the counts are skipped, since a stopping caller does not read them.
            return {"indexed": attempted, "newly_indexed": newly_indexed, "no_terms": no_terms, "failed": failed,
                    "remaining": None, "never_attempted": None, "stopped": True}
        art_id = art.id
        try:
            out = index_article(session, art, extractor=extractor)
            attempted += 1
            if int(out.get("mentions") or 0) > 0:
                newly_indexed += 1
            else:
                no_terms += 1
        except Exception as exc:  # noqa: BLE001 - one bad article must not abort the batch
            session.rollback()
            attempted += 1
            failed += 1
            log_failure(_LOG, f"indexing article {art_id} failed", exc, level=logging.WARNING)
            _mark_index_attempt(session, art_id)
    if should_stop is not None and should_stop():
        # A stop during the last article: the two corpus-wide counts below are skipped too (R689).
        return {"indexed": attempted, "newly_indexed": newly_indexed, "no_terms": no_terms, "failed": failed,
                "remaining": None, "never_attempted": None, "stopped": True}
    unindexed = _unindexed_query(session)
    remaining = unindexed.count()
    never_attempted = unindexed.filter(Article.keyword_indexed_at.is_(None)).count()
    return {
        "indexed": attempted,
        "newly_indexed": newly_indexed,
        "no_terms": no_terms,
        "failed": failed,
        "remaining": remaining,
        "never_attempted": never_attempted,
    }


# Articles per precompute window (restore-merge re-index perf, 2026-07-19): bounds
# peak RAM to one window's worth of decompressed article text + extracted terms
# regardless of how many articles a single restore merges (a field corpus can merge
# hundreds of thousands at once) -- the same P0.1 bounded-RAM discipline the backup
# engine itself follows. Deliberately independent of (and typically larger than)
# ``commit_batch``: precomputation holds no DB session/lock at all, so it can be
# windowed generously to amortise process-pool spawn cost, while the DB-apply
# commits within a window stay grouped in the smaller, write-gate-friendly
# ``commit_batch`` chunks reindex_all_batch already established.
_PRECOMPUTE_WINDOW = 500

# Ids per ``IN (...)`` when loading a window (see reindex_articles). SQLite's default
# host-parameter ceiling is 999, so a window is loaded in chunks rather than one
# statement -- raising ``_PRECOMPUTE_WINDOW`` above that must not turn a perf change
# into an OperationalError. A module constant, not a literal, so a test can shrink it
# and prove the chunking on a small corpus instead of seeding a thousand articles.
_ID_CHUNK = 900


def _reindex_articles_impl(
    session: Session,
    *,
    extractor,
    article_ids: list[int],
    commit_batch: int = 1,
    workers: int | None = None,
    scope: str = "full",
    progress_cb: Callable[[int, int], None] | None = None,
    stats: dict | None = None,
    should_stop: Callable[[], bool] | None = None,
    bump_epoch: bool = True,
    defer_counters: bool = False,
    should_flush: Callable[[int, float], bool] | None = None,
    drain_pool: Any = None,
) -> dict:
    """Recompute CORE-ENGINE derived metadata for an EXPLICIT set of articles.

    Used after a backup MERGE (maintainer ruling 2026-06-19 P0-4): an imported
    backup may have been produced by an OLDER extraction engine, so its merged-in
    keyword/date/place/entity rows can be misaligned with the CURRENT engine.
    ``index_article`` rewrites each article's difference, so it OVERWRITES those
    rows with current-engine output (keywords, mentions, sentiment, when/where/who).
    AI artifacts (``article_analyses`` summaries/translations + the AI-derived keyword
    rows) are NOT touched by ``index_article``, so they stay verbatim. Idempotent; one
    bad article never aborts the batch (the restore is already committed + additive).

    ``commit_batch`` (default 1 = the original per-article-commit behaviour, byte-
    identical): >1 commits every N articles instead of once per article, mirroring
    :func:`reindex_all_batch`'s proven pattern exactly -- a batch-commit failure (a
    transient lock, or an error building one article's mentions) rolls the batch back
    and REDOES it one article at a time (each committed, a bad/locked one isolated),
    so a collision never drops a batch-mate.

    ``workers`` / the parallel precompute (2026-07-19, field report: a large restore
    pinned one CPU core for hours while the other cores sat idle and disk writes
    trickled to a crawl): the two CPU-bound, DB-free steps inside ``index_article``
    -- keyword extraction and sentiment scoring -- are precomputed for a WINDOW of
    articles via :func:`src.analytics.reindex_parallel.precompute_batch` (a bounded
    process pool when the window is large enough; ``workers=0`` or a tiny remainder
    always falls back to the exact serial computation). Everything else (old-
    contribution accounting, the mention-row diff write, counter deltas, when/where/who,
    the commit itself) is UNCHANGED and still runs here, serially, in this session.

    ``progress_cb(done, total)``, if given, is called after every article is
    finalised (reindexed or failed) so a caller can show real progress instead of a
    frozen bar during what used to be an entirely silent phase -- report-only,
    wrapped so a reporting error can never affect the re-index.

    ``stats`` (optional out-parameter, 2026-07-29 "instrument first"): fills in the
    measured split -- ``load_s`` (fetch + decompress the article bodies), ``precompute_s``
    (the pure, parallelisable extraction + sentiment), ``apply_s`` (the serial DB write:
    the mention-row diff write, counter deltas, when/where/who, commits) and the
    ``precompute`` sub-dict from :func:`~src.analytics.reindex_parallel.precompute_batch`
    naming WHICH path ran. That split is the whole point: it says whether a slow
    re-index is CPU-bound (precompute), write-bound (apply), or silently degraded to
    one core -- three very different fixes. An out-parameter, so the RETURN shape stays
    exactly ``{"reindexed", "failed"}`` and every existing exact-equality assertion on
    it keeps passing.

    ``should_stop`` (2026-07-29): polled at each precompute-window boundary so a
    long post-swap re-index can be stopped by the operator. It returns the counts
    achieved so far rather than raising -- a stopped re-index is not a failure, and
    every article it DID finish is committed and correct. The caller distinguishes
    "stopped early" from "finished" by comparing the returned total against the
    ids it asked for.

    ``should_flush(staged, held_s)`` (2026-10-13, write-gate holds): asked after every article a batch
    has staged, with the number of articles the open batch holds and the seconds since the batch took
    the single-writer gate (taken before its first article is read, with the wait for it left out, so
    that is how long THIS batch has held it). It is asked between articles: a hold is the target plus
    the article in flight plus the commit.
    ``True`` commits the batch NOW, however few articles it holds; the batch is never empty when it is
    asked, so the floor is one article. It exists so the CALLER owns the policy -- a drain that runs
    ``commit_batch=200`` because nothing is collecting still has to give the gate back to a writer that
    arrives (a UI save, a settings write), and 200 articles are 36 s of gate at the 333 articles a minute
    the field measured and 60 to 175 s on the machine that crashed. ``commit_batch`` stays the CEILING; this
    can only make a commit earlier, never later. A callable that raises is dropped for the rest of the
    call (a policy bug must not abort a re-index, and must not be asked again on every article) and the
    batch width alone then decides. ``None`` (the default) is the count rule byte-for-byte.

    ``drain_pool`` (row 1032): a :class:`~src.analytics.reindex_parallel.DrainPool` the CALLER keeps across calls, so a caller
    that pages through the corpus (the Settings re-index job) starts its worker processes once per run rather than once per
    page (row 416's reason: a fresh worker reloads every dictionary it meets). The caller closes it; this call closes it only
    to kill a window still computing ahead when it ends early (an exception), exactly as it does its own. ``None`` (the
    default) is one pool for this call, closed when it returns, as before.

    ``bump_epoch`` (default True = the original behaviour, byte-identical) lets a
    caller that LOOPS over this function take the corpus-epoch bump itself, ONCE per
    run, instead of paying it once per call. The bump takes the single-writer gate and
    commits, and :class:`~src.analytics.reindex_job.ReindexJobManager` calls this once
    per 300-article page -- so a 1.28 M-article re-index bought ~4,270 gate
    acquisitions for one logical mutation, against the bump's own documented contract
    ("invoke it ONCE per logical mutation ... never in a per-row loop"). A caller that
    passes False MUST bump at the START of its run AND again at the END: a start-only
    bump would leave a rollup snapshot taken mid-run at a constant epoch, and an
    incremental merge across a re-index (rows changed in place below its watermark) is exactly the stale count the
    epoch exists to prevent. Per-batch bumping closed that window by accident; the end
    bump closes it on purpose."""
    total = len(article_ids)
    reindexed = 0
    failed = 0
    #: Ids of the windows this call walked that name no article it could load: an article deleted since the caller listed it, or a stand-in
    #: (which is never re-indexed). Reported through ``stats["absent"]``: a caller that stamps a batch complete when ``reindexed + failed``
    #: reaches its total must count them, or a batch holding one is never finished.
    absent = 0
    # Bound HERE, above the nested helpers that declare them ``nonlocal``, not beside
    # the other timers further down. Python resolves a ``nonlocal`` to a binding
    # anywhere in the enclosing scope regardless of order, but mypy only walks
    # bindings that TEXTUALLY PRECEDE the nested def, so an initialisation below the
    # helpers reads to it as "no binding for nonlocal" and fails the ratchet on code
    # that runs correctly. Keep these two beside ``reindexed``/``failed``, which are
    # accumulators of the same kind and already had to live up here for that reason.
    _apply_index_s = _apply_commit_s = 0.0
    # How the BATCHED path ended its batches (write-gate holds): commits that landed, how many of them ``should_flush`` ended early, and
    # the longest a batch held the gate -- from the moment it took the gate for its first article to the commit or rollback that ended
    # it, a failed commit included. None until a batch has ended: the one-commit-per-article path (``commit_batch`` 1) commits inside
    # ``index_article`` and measures nothing here, and a zero would read as an instant hold.
    _batch_commits = _early_batch_commits = 0
    _longest_batch_s: float | None = None
    # Mention rows the committed articles NOW HOLD (rows left alone included: it is the
    # keywords/h numerator the job reports, so the figure keeps meaning "keywords processed"
    # across the change to a diff write; ``mention_diff`` below says how many were rewritten).
    # A real measurement of the same work, never the article rate multiplied by an assumed
    # average per article.
    mentions_written = 0
    # What the mention rewrite did, in rows, banked only when a commit lands (like
    # ``mentions_written``): rows left alone, updated in place, deleted, inserted. Together
    # they say how much of a re-index was real change and how much was rewriting the same
    # row, which is what decides whether the diff write earns its keep on a given corpus.
    mention_diff = {"kept": 0, "updated": 0, "removed": 0, "added": 0}
    # Seconds inside index_article by part (index_article's ``timings`` out-parameter).
    _split: dict[str, float] = {}
    commit_batch = max(1, commit_batch)

    # R22 -- counters deferred for an EXCLUSIVE drain, disclosed as estimated meanwhile.
    #
    # THE MARKER IS OPENED AND COMMITTED BEFORE THE FIRST ARTICLE, which is the ordering
    # the whole guarantee rests on: an article committed without counter maintenance
    # while no durable marker exists is a counter that drifted with nothing recording it,
    # and counter_envelope would go on reporting `exact` over it after a crash.
    #
    # IF THE MARKER CANNOT BE OPENED, WE DO NOT DEFER. Falling back to maintaining the
    # counters costs speed; deferring without the disclosure costs the truth of every
    # counter-backed number on the Insights surface, and only one of those is ours to
    # trade away. Bound to a local (not re-read per article) so the run cannot change
    # its mind halfway and leave half the articles maintained.
    # WHOEVER OPENS THE MARKER OWNS THE RECONCILE, and that distinction is not
    # bookkeeping -- it is what stops a multi-batch drain from being SLOWER than no
    # deferral at all. The drain calls this once PER IMPORT BATCH; if each call
    # reconciled at its own end, a ten-batch drain would pay ten whole-corpus GROUP BYs
    # over 11 M keywords (~86-104 s per pass measured at 3.06 M) to save the per-article
    # updates of one batch. So an ALREADY-OPEN marker means an outer caller is running
    # the drain and will reconcile once at the end; this call only stops maintaining.
    _deferring = _owns_deferral = False
    if defer_counters:
        from src.analytics.counter_deferral import is_deferral_open, open_deferral

        try:
            if is_deferral_open(session):
                _deferring = True  # an outer drain owns the lifecycle
            else:
                open_deferral(session, reason=f"reindex_articles({len(article_ids)} articles)")
                _deferring = _owns_deferral = True
        except Exception as exc:  # noqa: BLE001 - no marker, no deferral; the run still runs
            log_failure(_LOG, "could not open the counter-deferral marker; maintaining counters inline", exc, level=logging.WARNING)

    # Re-index rewrites an article's mentions (the difference only, see _write_mention_diff:
    # changed rows are updated in place, gone ones deleted, new ones inserted), so the
    # disposable columnar rollup must FULL-rebuild rather than incrementally merge (the D3
    # double-count guard). This is ALSO the
    # restore-merge path: reindex_imported_articles re-indexes the merged articles against
    # the live DB after the atomic swap, so bumping here covers restore too. Best-effort.
    if article_ids and bump_epoch:
        from src.analytics.corpus_epoch import bump_corpus_epoch

        bump_corpus_epoch(session, reason="reindex_articles")
    from src.analytics.reindex_parallel import ArticleDerivatives, Task, precompute_batch
    from src.database.write import run_write_with_retry

    def _report() -> None:
        if progress_cb is not None:
            try:
                progress_cb(reindexed + failed, total)
            except Exception:  # noqa: BLE001 - progress reporting must never break a re-index
                pass

    def _derived_args(
        deriv: ArticleDerivatives | None,
    ) -> tuple[
        list[ExtractedTerm] | None, tuple[float | None, str | None] | None, dict | None
    ]:
        # A precompute error for THIS article (isolated by reindex_parallel, never
        # dropping the rest of the window) falls back to index_article's own inline
        # computation for just this one -- so a single bad article never loses its
        # re-index, it only loses the parallelism for itself.
        if deriv is None or deriv.error is not None:
            return None, None, None
        # deriv.www is None on the serial/fallback path, which index_article reads as
        # "extract inline" -- correct-and-slower, never silently-empty.
        return deriv.terms, (deriv.sentiment_score, deriv.sentiment_label), deriv.www

    # Audit finding 2026-07-17: index_article's own contract explicitly re-raises a
    # transient lock so a caller's run_write_with_retry can roll back and redo it
    # (see index_article's docstring + the ingest-path reference implementation,
    # src/ingest/pipeline.py::_maybe_index_keywords) -- this caller never honoured
    # that contract, so a lock hit while re-indexing after a restore permanently
    # marked the article "failed" instead of retrying (idempotent re-index
    # reproduces the full result on redo, so nothing is lost by retrying).
    def _reindex_one_committed_with_retry(
        article: Article, deriv: ArticleDerivatives | None, content: str | None = None
    ) -> None:
        nonlocal mentions_written
        terms, sentiment, www = _derived_args(deriv)
        res = run_write_with_retry(
            lambda: index_article(
                session,
                article,
                extractor=extractor,
                scope=scope,
                content=content,
                precomputed_terms=terms,
                precomputed_sentiment=sentiment,
                precomputed_www=www,
                maintain_counters=not _deferring,
                timings=_split,
            ),
            session=session,
            label=f"reindex_articles[{article.id}]",
        )
        # Counted ONLY on the committed paths, so a batch that rolls back and redoes
        # per-article cannot count its articles twice. A rate is worth having only if
        # its numerator is what actually reached the database.
        mentions_written += int((res or {}).get("mentions", 0) or 0)
        for _k in mention_diff:
            mention_diff[_k] += int((res or {}).get(f"mentions_{_k}", 0) or 0)

    def _redo_committed(items: list[tuple[Article, ArticleDerivatives | None]]) -> None:
        """One-at-a-time, COMMITTED redo after a batch-commit failure -- mirrors
        reindex_all_batch's proven no-loss fallback: isolates one bad/locked
        article, never drops its batch-mates (re-index is idempotent, so the
        redo reproduces the full result)."""
        nonlocal reindexed, failed
        for article, deriv in items:
            try:
                _reindex_one_committed_with_retry(article, deriv)
                reindexed += 1
            except Exception as exc:  # noqa: BLE001 - isolate one bad/locked article
                session.rollback()
                failed += 1
                log_failure(_LOG, f"re-index of imported article {article.id} failed (redo)", exc, level=logging.WARNING)
            _report()

    def _apply_window(
        articles: list[Article], derivs: dict[int, ArticleDerivatives], content_by_id: dict[int, str]
    ) -> None:
        """Apply one window's precomputed derivatives to the DB, batching commits
        per ``commit_batch``. A fresh, single-call scope (never nested in the
        window loop below) so ``pending``/``_flush`` are unambiguous locals, not a
        closure over a variable a loop reassigns."""
        nonlocal reindexed, failed, _apply_index_s
        if commit_batch <= 1:
            for art in articles:
                try:
                    _reindex_one_committed_with_retry(art, derivs.get(art.id), content_by_id.get(art.id))
                    reindexed += 1
                except Exception as exc:  # noqa: BLE001 - one bad/exhausted-retry article must not abort the batch
                    session.rollback()
                    failed += 1
                    log_failure(_LOG, f"re-index of imported article {art.id} failed", exc, level=logging.WARNING)
                _report()
            return

        from src.database.writer import hold_write_window

        pending: list[tuple[Article, ArticleDerivatives | None]] = []
        # Row 529: the batch's keyword counter deltas, written once by _flush before its commit. A rollback discards them with
        # the batch, and the per-article redo writes each article's own as before.
        staged_counters: dict[int, list[int]] = {}
        known_absent: set[int] = set()  # the open batch's articles found with no mention row when it took the gate

        def _take(ids: set[int], aid: int | None) -> bool:
            if aid in ids:
                ids.discard(aid)
                return True
            return False
        staged_mentions = 0  # this batch's mentions, banked only if the commit lands
        staged_diff = dict.fromkeys(mention_diff, 0)  # likewise, mutated in place
        # When the batch in flight took the gate: stamped at the first article of every batch, after ``hold_write_window`` has
        # returned, so another writer's hold that this batch queued behind is not counted as the drain's. Never carried over.
        batch_opened = time.monotonic()
        hold_open = False  # ``batch_opened`` is a real stamp: a batch has taken the gate and nothing has ended its hold yet
        early_flush = False  # the open batch is being committed because ``should_flush`` said so, not because it is full

        def _wants_flush() -> bool:
            """The caller's early-commit policy, asked of a non-empty batch; never raises."""
            nonlocal should_flush
            if should_flush is None:
                return False
            try:
                return bool(should_flush(len(pending), time.monotonic() - batch_opened))
            except Exception as exc:  # noqa: BLE001 - a policy bug must not abort a re-index
                # The TYPE only (the passphrase rule: a callable's own words are not ours to record), and dropped for the rest of
                # the call, so a broken policy costs one line rather than one per article.
                _LOG.warning("the early-commit policy raised %s; the batch width decides from here", type(exc).__name__)
                should_flush = None
                return False

        def _note_hold() -> None:
            """The batch's gate hold ended (a commit or a rollback): keep the longest one this call has seen."""
            nonlocal _longest_batch_s, hold_open
            if not hold_open:  # the window was never taken (it failed, or this is a second end for one hold)
                return
            hold_open = False
            held = time.monotonic() - batch_opened
            _longest_batch_s = held if _longest_batch_s is None else max(_longest_batch_s, held)

        def _flush() -> None:
            nonlocal reindexed, _apply_commit_s, _apply_index_s, mentions_written, staged_mentions, _batch_commits, _early_batch_commits
            if not pending:
                return
            try:
                if staged_counters:
                    # Timed as index work, beside the per-article counters it replaces, so apply_split keeps adding up.
                    _t_cw = time.monotonic()
                    _write_staged_counter_deltas(session, staged_counters)
                    _cw = time.monotonic() - _t_cw
                    _split["counters_s"] = _split.get("counters_s", 0.0) + _cw
                    _apply_index_s += _cw
                _t_c = time.monotonic()
                session.commit()
                _apply_commit_s += time.monotonic() - _t_c
                _note_hold()
                # Counted where the commit LANDED, like the mentions: a batch that rolled back and was redone one article at a time
                # is not a commit of this width, and its redo holds the gate per article.
                _batch_commits += 1
                _early_batch_commits += 1 if early_flush else 0
                reindexed += len(pending)
                mentions_written += staged_mentions
                for _k, _v in staged_diff.items():
                    mention_diff[_k] += _v
            except Exception:  # noqa: BLE001 - a lock/collision must not drop batch-mates
                session.rollback()
                # A commit that raises ends the hold too, and it is the long holds that fail. Two ends are NOT noted, on purpose: a
                # rollback that itself raises, and a commit that raises something that is not an Exception (KeyboardInterrupt,
                # SystemExit). Both abort the whole call, so the stats this feeds are never published for it, and the gate is given
                # back by the session's transaction end, not by this code.
                _note_hold()
                # The rollback un-wrote every staged mention; _redo_committed counts
                # what it re-writes, so banking them here too would double-count.
                _redo_committed(list(pending))
            staged_mentions = 0
            staged_diff.update(dict.fromkeys(staged_diff, 0))
            staged_counters.clear()
            pending.clear()
            _report()

        for _pos, art in enumerate(articles):
            deriv = derivs.get(art.id)
            terms, sentiment, www = _derived_args(deriv)
            _t_i = time.monotonic()
            try:
                if not pending:
                    # This article opens a batch: take the gate now (index_article would, a moment later, and finds it taken) so the
                    # clock starts when it is HELD, not when it was asked for. Inside the try because a store that fails here
                    # fails the article, like any other read.
                    # ``hold_open`` only when the window really is held: on a session the gate does not cover (it returns False) there
                    # is no gate hold to time, and ``longest_batch_s`` must stay None rather than publish wall time as a hold.
                    held_gate = hold_write_window(session)
                    batch_opened = time.monotonic()
                    hold_open = bool(held_gate)
                    # Row 529: which of the batch's articles have no mention row at all, asked once inside the hold the batch
                    # keeps until its commit (nothing else writes an article's mention rows), so each of those skips its own
                    # read. A first index after an import is the common case; a re-index finds rows and reads them as before.
                    _left = [a.id for a in articles[_pos : _pos + commit_batch] if a.id is not None]
                    with_rows = articles_with_stored_mentions(session, _left)
                    known_absent = set(_left) - with_rows
                _res = index_article(
                    session,
                    art,
                    extractor=extractor,
                    scope=scope,
                    commit=False,
                    content=content_by_id.get(art.id),
                    precomputed_terms=terms,
                    precomputed_sentiment=sentiment,
                    precomputed_www=www,
                    maintain_counters=not _deferring,
                    timings=_split,
                    staged_counters=staged_counters,
                    # Taken, not just read: an id listed twice is absent only the first time, so its second pass reads.
                    mentions_known_absent=_take(known_absent, art.id),
                )
                if len(staged_counters) >= STAGED_COUNTER_CAP:
                    # Bounded memory: past the cap the staged deltas are written now, in the batch's own transaction (a
                    # rollback still undoes them), and staging starts again empty.
                    _t_cw = time.monotonic()
                    _write_staged_counter_deltas(session, staged_counters)
                    _split["counters_s"] = _split.get("counters_s", 0.0) + time.monotonic() - _t_cw
                    staged_counters.clear()
                pending.append((art, deriv))
                staged_mentions += int((_res or {}).get("mentions", 0) or 0)
                for _k in staged_diff:
                    staged_diff[_k] += int((_res or {}).get(f"mentions_{_k}", 0) or 0)
                _apply_index_s += time.monotonic() - _t_i
            except Exception as exc:  # noqa: BLE001 - this article corrupted the in-flight batch
                # A rollback here drops THIS article's partial work AND every
                # already-staged-but-uncommitted batch-mate in ``pending`` (they were
                # never flushed to a savepoint of their own) -- so redo the accumulated
                # survivors one at a time, COMMITTED, exactly like reindex_all_batch's
                # proven fallback, rather than silently losing them.
                session.rollback()
                _note_hold()
                staged_mentions = 0  # rolled away with the batch
                staged_diff.update(dict.fromkeys(staged_diff, 0))
                staged_counters.clear()  # likewise: the redo writes each article's own
                redo = list(pending)
                pending.clear()
                _redo_committed(redo)
                failed += 1
                log_failure(_LOG, f"re-index of imported article {art.id} failed (batch)", exc, level=logging.WARNING)
                _report()
                continue
            if len(pending) >= commit_batch:
                _flush()
            elif _wants_flush():
                early_flush = True
                _flush()
                early_flush = False
        _flush()

    _pre_stats: dict = {}
    _load_s = _pre_s = _apply_s = 0.0
    _pre_wait_s = 0.0  # seconds this thread actually waited for a precompute
    # apply_s is the serial 94% of a re-index (field logs 2026-07-31: 758 s of an
    # 806 s run) and, like prepare_staged before it, was ONE opaque number. It is
    # two unrelated costs: staging each article (keyword lookups, mention rows,
    # when/where/who, sentiment) and the periodic COMMIT (fsync + WAL through the
    # codec). Which dominates decides whether the next fix is a query change or a
    # durability one -- and a measured 1.9x on the keyword lookup turned out to be
    # 0.2% of apply, so guessing here has already been tried and was wrong.
    # (``_apply_index_s``/``_apply_commit_s`` are initialised at the top of this
    # function, beside ``reindexed``/``failed`` — see the note there.)
    _t_all = time.monotonic()

    def _fetch_articles(window_ids: list[int]) -> list[Article]:
        """One window's articles, in the caller's order. ALWAYS on the calling thread: it uses the session."""
        articles: list[Article] = []
        # ONE query per chunk instead of one per article. ``session.get`` is a PK
        # lookup, so this reads exactly the same rows and drags exactly the same bytes
        # through the SQLCipher codec -- what it removes is up to _PRECOMPUTE_WINDOW
        # separate statement round trips per window, spent on the one phase where every
        # precompute worker sits idle (the loop is strictly load -> precompute -> apply).
        #
        # THE RE-ORDER BELOW IS NOT COSMETIC. An ``IN (...)`` result set has NO
        # guaranteed order, and the caller's resume cursor maps a COUNT back onto this
        # list: merge.py's `_tracked` stamps `ids[done - 1]` as the last finalised
        # article, and the resume then keeps only `i > watermark` ("every id at or below
        # it is already re-indexed"). So if a window were staged in any order other than
        # the caller's, the watermark would name an id that is NOT the last one
        # finalised, and the ascending resume would skip every article between them --
        # permanently, and silently. That is precisely the unbounded-invisibility the
        # option-(a) ruling's durable cursor exists to prevent, so the order is restored
        # here explicitly and pinned by a test rather than inherited from a query plan.
        _by_id: dict[int, Article] = {}
        for _c in range(0, len(window_ids), _ID_CHUNK):
            _chunk = window_ids[_c : _c + _ID_CHUNK]
            # A stand-in is never re-indexed: its text is empty, so the pass would replace the mentions a salvage copy KEPT for the lost article with none.
            for _a in session.query(Article).filter(Article.id.in_(_chunk), not_a_stand_in_article_id(Article.id)).all():
                _by_id[_a.id] = _a
        for aid in window_ids:
            art = _by_id.get(aid)
            if art is not None:
                articles.append(art)
        return articles

    def _load_window(window_ids: list[int]) -> tuple[list[Article], list[Task], dict[int, str], float]:
        """Read one window's articles and build its tasks, with the seconds it took. On the calling thread (the session)."""
        _t0 = time.monotonic()
        articles = _fetch_articles(window_ids)
        if not articles:
            return articles, [], {}, time.monotonic() - _t0

        # Precompute (parallel when it's worth it; always falls back to serial
        # in-process on any pool trouble -- see reindex_parallel's docstring).
        # ``content_by_id`` is kept so the DB-apply pass reuses the already-
        # decompressed text instead of decompressing every article a second time.
        # Annotated because the two shapes are BOTH valid Tasks: the sixth element is
        # the optional when/where/who opt-in, and a full re-index appends it while a
        # keywords-only one does not. Without this, the element type is inferred from
        # whichever branch appends first and the other is rejected.
        tasks: list[Task] = []
        content_by_id: dict[int, str] = {}
        _t0 = time.monotonic()
        for art in articles:
            body = art.get_content() if hasattr(art, "get_content") else (art.content or "")
            lang = _resolve_known_language(art, body)
            # The sixth element opts this article into POOLED when/where/who
            # extraction (2026-07-30): plain scalars only -- the article's country
            # for place disambiguation, and its own observed date as the anchor for
            # relative forms ("yesterday", a bare weekday). No ORM object crosses
            # the process boundary. Measured: date+place extraction is ~200-300 ms
            # on a 25-50 KB body versus ~36 ms for the keyword half, so leaving it
            # inline capped the whole re-index at ~2-3 articles/sec no matter how
            # many workers were running.
            observed = art.published_at or art.created_at
            www_ctx = (
                art.country,
                observed.date().isoformat() if observed else None,
                None,  # `today`: the store's own default, never a worker's clock
                # R697: the date language is the article's OWN column, the value the inline
                # store and the ingest precompute pass; `lang or "en"` below is only the
                # keyword stoplist pick. Read after _resolve_known_language, which clears a
                # tag the script refutes.
                art.language,
                # The text the inline store reads for places and entities (``article.content``), handed over only when it is
                # not the keyword text: an article kept compressed. See reindex_parallel._extract_www.
                None if (art.content or "") == body else (art.content or ""),
            )
            if scope in ("full", "www"):
                tasks.append((art.id, body, art.title or "", lang or "en", lang, www_ctx))
            else:
                # KEYWORDS-ONLY: index_article skips the when/where/who pass entirely, so
                # precomputing it would hand every worker the EXPENSIVE half (~200-300 ms
                # a body, against ~36 ms for the keyword half) to produce a result the
                # apply pass then discards. The sixth element is optional exactly for
                # this; omitting it is the documented "do not precompute WWW" signal.
                # It matters because "Clean up keywords" -- the button behind the field
                # report this parallelisation answers -- is the keywords-only scope.
                tasks.append((art.id, body, art.title or "", lang or "en", lang))
            content_by_id[art.id] = body
        return articles, tasks, content_by_id, time.monotonic() - _t0

    def _precompute(
        tasks: list[Task], stats_out: dict, *, serial_fallback: bool = True
    ) -> tuple[dict[int, ArticleDerivatives], float]:
        _t = time.monotonic()
        out = precompute_batch(tasks, extractor=extractor, workers=workers, stats=stats_out, serial_fallback=serial_fallback,
                               drain_pool=_drain_pool)
        return out, time.monotonic() - _t

    def _fold_pre_stats(extra: dict) -> None:
        """Fold a window-ahead's own precompute stats into the run's, once that window is actually used (a window computed ahead and
        then discarded by a stop is never counted)."""
        for k, v in extra.items():
            if k == "by_path":
                by = _pre_stats.setdefault("by_path", {})
                for path, n in v.items():
                    by[path] = by.get(path, 0) + n
            elif k == "seconds":
                _pre_stats[k] = round(_pre_stats.get(k, 0.0) + v, 3)
            elif isinstance(v, int | float):
                _pre_stats[k] = _pre_stats.get(k, 0) + v

    # PIPELINED PRECOMPUTE (R723, 2026-11-15). The loop was strictly load -> precompute -> apply, so the pool sat idle for the
    # whole apply and the writer sat idle for the whole precompute. When the next window's precompute will run in the POOL, its
    # text is read and its precompute started before this window is applied, in a helper thread that only waits on the worker
    # processes. Only then, and never with an in-process fallback (``serial_fallback=False``): a serial precompute would run in
    # this process during an apply that holds the write gate, take the GIL from it and lengthen every hold the collector waits
    # behind, so a pool that fails ahead raises ``PoolUnavailable`` and this thread computes the window itself, between applies.
    # Windows are still APPLIED strictly in order, so the resume cursor's count-to-id mapping is unchanged; at most one window is
    # ahead. Its Article rows are fetched AGAIN, in one query, when it is applied: the current window's commits expire the objects
    # read ahead, and touching them would reload each one by itself inside the gate hold. A window computed ahead that a stop
    # discards is left to finish on its own (bounded by the pool timeout) rather than waited for, and none of its figures are
    # counted. OO_REINDEX_PIPELINE=0 switches it off.
    import os as _os
    from concurrent.futures import Future, ThreadPoolExecutor

    from src.analytics.reindex_parallel import DrainPool, PoolUnavailable, _serial, uses_pool

    _pipeline_on = _os.getenv("OO_REINDEX_PIPELINE", "1").strip() != "0"
    _windows = [article_ids[w : w + _PRECOMPUTE_WINDOW] for w in range(0, len(article_ids), _PRECOMPUTE_WINDOW)]
    # The next window's tasks and text, its precompute in flight, that precompute's own stats, and the seconds its read took.
    _ahead: tuple[list[Task], dict[int, str], Future, dict, float] | None = None
    _ahead_pool: ThreadPoolExecutor | None = None
    # ROW 425: the window computed ahead whose result has not been taken yet. ``_ahead`` is emptied when its turn
    # STARTS, before the article read and the wait for its result; this stays set until that result is taken, so a
    # stop or an exception in between (Ctrl-C during the read or the wait) still kills that window rather than waits.
    _pending_fut: Future | None = None
    _pipelined_windows = 0
    # ROW 416: ONE worker pool for the whole drain rather than one per window -- a fresh worker reloads every dictionary
    # it meets (about 4.4 s of CPU per worker on a mixed-language window), and a long drain paid that once per window.
    # Recycled after a measured number of articles to bound worker memory; see DrainPool. Closed in the finally below.
    _own_pool = drain_pool is None
    _drain_pool = DrainPool() if _own_pool else drain_pool
    # A kept pool's counters run across calls: this call reports its own share of them.
    _pool_base = {"started": _drain_pool.started, "recycled": _drain_pool.recycled, "broken": _drain_pool.broken,
                  "shrunk": _drain_pool.shrunk}
    #: Windows this call walked to their end, in order (row 1032): a paging caller that stops it at a window boundary resumes
    #: from the last id of the last walked window, which is an honest watermark because the windows are consecutive slices.
    _walked = 0
    try:
        for _wi, window_ids in enumerate(_windows):
            _walked = _wi
            # Cooperative stop (field ruling 2026-07-29 item 15): a POST-SWAP import
            # Stop must be able to reach the re-index, which is by far the longest
            # remaining phase -- a Stop that could not would be a button that does
            # nothing for hours. Checked at the WINDOW boundary, which is the one
            # place with no accumulated-but-uncommitted work: the previous window's
            # _apply_window has already flushed, so nothing a batch-mate contributed
            # can be lost here (the standing mid-batch-rollback-discards-siblings
            # lesson). Returning early leaves done < total, so the caller does NOT
            # stamp the batch complete and its durable cursor resumes exactly here.
            if should_stop is not None and should_stop():
                break
            _walked = _wi + 1
            _t0 = time.monotonic()
            if _ahead is not None:
                tasks, content_by_id, _fut, _fut_stats, _ahead_load_s = _ahead
                _ahead = None
                articles = _fetch_articles(window_ids)
                _load_s += _ahead_load_s + (time.monotonic() - _t0)
            else:
                articles, tasks, content_by_id, _secs = _load_window(window_ids)
                _load_s += _secs
                _fut = None
            absent += len(window_ids) - len(articles)
            if not articles:
                if _fut is not None:
                    # Every article read ahead is gone: let its pool finish before the next window starts one of its own, so two
                    # full-width pools never run together. Its result is not used and its figures are not counted.
                    with contextlib.suppress(Exception):
                        _fut.result()
                    _pending_fut = None
                continue

            # Precompute (parallel when it's worth it; falls back to serial in-process on any pool trouble -- see
            # reindex_parallel's docstring). ``content_by_id`` is kept so the DB-apply pass reuses the already-decompressed text.
            # A window computed ahead counts the seconds it RAN, not the seconds this thread waited for it, so with the overlap
            # precompute_s + apply_s may exceed wall_s; ``precompute_wait_s`` is the wait and ``pipelined_windows`` how often.
            _t0 = time.monotonic()
            if _fut is not None:
                try:
                    derivs, _secs = _fut.result()
                    _pending_fut = None
                    _pipelined_windows += 1
                except PoolUnavailable:
                    _pending_fut = None
                    # Straight to serial, here: asking the pool again would wait out a second pool timeout on a wedged pool
                    # before the same serial redo. Counted once, as the fallback it is.
                    _ts = time.monotonic()
                    derivs = _serial(tasks, extractor)
                    _secs = time.monotonic() - _ts
                    _fut_stats = {
                        "windows": 1, "articles": len(tasks), "seconds": float(_fut_stats.get("seconds") or 0.0) + _secs,
                        "by_path": {"fallback": 1},
                    }
                _fold_pre_stats(_fut_stats)
            else:
                derivs, _secs = _precompute(tasks, _pre_stats)
            _pre_s += _secs
            _pre_wait_s += time.monotonic() - _t0

            # Start the NEXT window before applying this one, when its precompute will run in the pool. A failure to read it here
            # is left for its own turn, so this window is applied (and its progress kept) first.
            nxt = _windows[_wi + 1] if _wi + 1 < len(_windows) else None
            if _pipeline_on and nxt is not None and uses_pool(len(nxt), extractor=extractor, workers=workers, drain_pool=_drain_pool):
                try:
                    _n_art, n_tasks, n_content, n_secs = _load_window(nxt)
                except Exception as exc:  # noqa: BLE001 - read again, and raised, when the window's own turn comes
                    log_failure(_LOG, "reading the next re-index window ahead failed; it is read in its own turn", exc,
                                level=logging.WARNING)
                else:
                    if n_tasks and uses_pool(len(n_tasks), extractor=extractor, workers=workers, drain_pool=_drain_pool):
                        if _ahead_pool is None:
                            _ahead_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="oo-reindex-ahead")
                        n_stats: dict = {}
                        _pending_fut = _ahead_pool.submit(_precompute, n_tasks, n_stats, serial_fallback=False)
                        _ahead = (n_tasks, n_content, _pending_fut, n_stats, n_secs)
                    del _n_art  # applied from a fresh read in its own turn

            _t0 = time.monotonic()
            _apply_window(articles, derivs, content_by_id)
            _apply_s += time.monotonic() - _t0
    finally:
        if _ahead_pool is not None:
            # Nothing left ahead: the helper is idle and this returns at once. A window still ahead (a stop, or an exception or Ctrl-C in the
            # apply) is not waited for: a Stop is answered now, and the pool it runs in ends at the pool timeout at the latest.
            _ahead_pool.shutdown(wait=_pending_fut is None, cancel_futures=True)
        # A window still ahead (a stop, or an exception in the apply) is running in the kept pool: its workers are killed
        # rather than waited for, which also ends that window's helper thread at once instead of at the pool timeout.
        # A caller's pool stays open for its next call unless a window is still computing ahead in it: then it is closed for
        # good (a look-ahead on its way to ``acquire`` is refused), and the caller replaces it (row 1032, the re-index job).
        if _own_pool or _pending_fut is not None:
            _drain_pool.close(abandon=_pending_fut is not None)
        _pre_stats["pools_started"] = _drain_pool.started - _pool_base["started"]
        _pre_stats["pools_recycled"] = _drain_pool.recycled - _pool_base["recycled"]
        _pre_stats["pools_broken"] = _drain_pool.broken - _pool_base["broken"]
        _pre_stats["pools_shrunk"] = _drain_pool.shrunk - _pool_base["shrunk"]

    # The END of the exclusive drain, which is where R22 says the reconcile belongs. The
    # marker closes ONLY on a sweep that reports `complete` -- a budgeted pass that
    # stopped early has verified some keywords and not others, which is the exact state
    # reconcile_keyword_counters documents as one that "can never masquerade as exact".
    # An unfinished reconcile therefore leaves the disclosure standing, and the next
    # background pass resumes from its own durable cursor and closes it then.
    if _owns_deferral:
        finish_deferral(session)

    if stats is not None:
        done = reindexed + failed
        elapsed = time.monotonic() - _t_all
        stats.update({
            "articles": done,
            # Requested ids that named no article (deleted since, or a stand-in): not part of the return, which stays {"reindexed", "failed"}.
            "absent": absent,
            "windows_walked": _walked,
            "wall_s": round(elapsed, 3),
            "load_s": round(_load_s, 3),
            "precompute_s": round(_pre_s, 3),
            # R723: with the next window precomputed during this one's apply, the seconds the writer WAITED for a precompute,
            # and how many windows were started ahead. precompute_s minus precompute_wait_s is the work the overlap hid.
            "precompute_wait_s": round(_pre_wait_s, 3),
            "pipelined_windows": _pipelined_windows,
            "apply_s": round(_apply_s, 3),
            # The split of apply_s. They do not sum to it: the remainder is the
            # per-article bookkeeping between them, and calling that out is the
            # point -- a residual nobody can name is exactly what an aggregate hides.
            "apply_index_s": round(_apply_index_s, 3),
            "apply_commit_s": round(_apply_commit_s, 3),
            # How the batches ended (write-gate holds): commits that landed, how many ``should_flush`` ended early, and the longest a
            # batch held the gate (taken to commit or rollback), None when no batch ran: width 1 measures nothing here, and a zero would
            # read as an instant hold. ``commit_batch`` alone cannot say it, because the same width is seconds on one machine and minutes
            # on another.
            "batch_commits": _batch_commits,
            "early_batch_commits": _early_batch_commits,
            "longest_batch_s": round(_longest_batch_s, 3) if _longest_batch_s is not None else None,
            "precompute": _pre_stats,
            # A rate ONLY when both sides of the division are real. A zero-article or
            # zero-elapsed run reports None -- never a fabricated or infinite rate.
            "articles_per_second": round(done / elapsed, 2) if done and elapsed > 0 else None,
            # Mention rows the committed articles now HOLD, rows left alone included. Rides `stats` rather than the return for
            # the reason this out-parameter exists: callers assert the return shape
            # exactly, and a measurement is not part of the contract.
            "mentions_written": mentions_written,
            # Of those rows, how many were left alone (`kept`), changed in place
            # (`updated`), deleted (`removed`) and inserted (`added`): only the last three
            # touched the file. `mentions_kept` over `mentions_written` is the share of the
            # rewrite the diff write saved.
            "mentions_kept": mention_diff["kept"],
            "mentions_updated": mention_diff["updated"],
            "mentions_removed": mention_diff["removed"],
            "mentions_added": mention_diff["added"],
            # Seconds inside index_article by part. They do not sum to apply_index_s:
            # extraction already done elsewhere, keyword lookups and the stamp are the rest.
            "apply_split": {k: round(v, 3) for k, v in _split.items()},
        })

    return {"reindexed": reindexed, "failed": failed}


def finish_deferral(session: Session, *, should_stop: Callable[[], bool] | None = None) -> dict:
    """End a deferred-counter drain: reconcile everything, then lift the disclosure.

    ``should_stop`` is handed to the sweep, which polls it after every slice: the drain
    passes "an import has claimed the machine", so its closing sweep never runs on beside
    an import's snapshot, merge and swap. A stopped sweep is an incomplete one, so the
    marker stays open -- the honest direction -- for the next drain to finish.

    THE ONE PLACE the end of a deferral is implemented, so the outer drain
    (``_reindex_resume_worker``) and a self-contained ``reindex_articles`` call cannot
    drift apart on the two things that are easy to get wrong -- restarting rather than
    resuming, and closing only on a complete sweep.

    Never raises into its caller: a failed reconcile leaves the marker OPEN, which keeps
    the counters disclosed as ``estimated`` until a later pass finishes the job. That is
    the safe direction, and the asymmetry this whole mechanism is built on -- an
    understated freshness claim costs a little trust in the number, a false ``exact``
    costs all of it.
    """
    from src.analytics.counter_deferral import close_deferral

    try:
        # restart=True, not a resume: a resumed sweep would skip keywords an earlier
        # partial pass stamped BEFORE this drain drifted them, report `complete`, and
        # close the marker over a false `exact`.
        rec = reconcile_keyword_counters(
            session, budget_s=0, restart=True, should_stop=should_stop
        )
    except Exception as exc:  # noqa: BLE001 - a failed reconcile must not fail the re-index
        log_failure(_LOG, "deferred-counter reconcile failed; staying estimated", exc, level=logging.WARNING)
        return {"reconciled": False, "closed": False, "complete": False}
    if not rec.get("complete"):
        _LOG.warning("deferred-counter reconcile did not complete; staying estimated")
        return {
            "reconciled": True, "closed": False, "complete": False,
            "stopped": bool(rec.get("stopped")),
        }
    return {"reconciled": True, "closed": close_deferral(session), "complete": True}


@functools.wraps(_reindex_articles_impl)
def reindex_articles(*args: Any, **kwargs: Any) -> dict:
    """Recompute CORE-ENGINE derived metadata for an explicit set of articles (see ``_reindex_articles_impl``, whose signature and
    docstring this carries via ``functools.wraps``). The one addition is a larger SQLite page cache on the connections this thread
    uses for the run (:func:`src.analytics.reindex_cache.bulk_page_cache`); nothing else differs."""
    from src.analytics.reindex_cache import bulk_page_cache

    session = args[0] if args else kwargs["session"]
    # One commit per article hands the connection back to the pool each time, and the restore then drops the warm pages: no gain.
    batched = int(kwargs.get("commit_batch", args[1] if len(args) > 1 else 1) or 1) > 1
    with bulk_page_cache(session, None if batched else 0):
        return _reindex_articles_impl(*args, **kwargs)


def reindex_all_batch(
    session: Session,
    *,
    extractor,
    limit: int = 300,
    after_id: int = 0,
    scope: str = "full",
    commit_batch: int = 1,
    workers: int | None = None,
    stats: dict | None = None,
    bump_epoch: bool = True,
    should_flush: Callable[[int, float], bool] | None = None,
    drain_pool: Any = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """FORCE-re-index a batch of ALL articles (id > ``after_id``), oldest first.

    Unlike :func:`backfill_corpus` (which skips already-indexed articles), this
    recomputes EVERY article's CORE-ENGINE metadata — needed to drain stale rows an
    OLD engine produced (e.g. the pre-2026-06-20 .eml bodies that leaked bare CSS
    keywords before ``strip_markup`` landed). ``index_article`` rewrites the difference
    per article, so the new engine's output overwrites the old; AI artifacts
    (summaries/translations and the AI-derived keyword rows) are untouched. PAGED:
    returns ``last_id`` so the caller loops (after_id=last_id) until ``done``. One bad
    article never aborts the batch. Counts only — no score.

    ``commit_batch`` (keyword-engine Phase 1.3, COLLECTOR_WRITER_BATCHING.md): >1 commits
    every N articles instead of once per article — fewer fsyncs through the encrypted
    writer on a big re-index. Default 1 = the per-article behaviour, byte-identical. NO
    DATA LOSS: a batch-commit failure (a transient lock) OR an error building one
    article's mentions rolls the batch back and REDOES it one article at a time (each
    committed, a bad/locked one isolated) — the proven ``ingest_emails`` fallback;
    re-index is idempotent, so the redo reproduces the full result. The single-writer
    gate is HELD across a batch, so keep ``commit_batch`` modest for a background re-index
    that must interleave with a live scrape.

    ``bump_epoch`` is passed straight through to :func:`reindex_articles` -- see there.
    This function is PAGED, so its caller is a loop and is the one that knows where the
    run begins and ends; the job manager passes False and takes the two bumps itself.

    ``should_flush`` (2026-10-16, write-gate holds) is passed straight through too, and decided by the CALLER for the reason given
    there: whether a writer may be waiting is the caller's fact. Without it the width above is the only thing that ends a batch, so
    an operator who sets ``OO_REINDEX_COMMIT_BATCH=200`` holds the single-writer gate for 200 articles (36 s at the field's 333 a
    minute, 60 to 175 s on the machine that crashed) while a save from the UI waits. ``None`` (the default) is the count rule
    byte-for-byte.

    ``drain_pool`` is passed straight through too (row 1032): the paging caller keeps one worker pool for its whole run.

    ``should_stop`` (row 1032) is polled at each precompute-window boundary. A page now spans several windows, so stopping
    only between pages would make a pause, a cancel or an import that wants the machine wait out the whole page. A stopped
    page returns ``last_id`` = the last id of the last window it walked (the windows are consecutive slices of the page, and
    each is committed before the next begins), so the caller's watermark never skips an article; ``done`` is then False."""
    rows = (
        session.query(Article.id)
        .filter(Article.id > after_id)
        .order_by(Article.id)
        .limit(max(1, limit))
        .all()
    )
    ids = [r[0] for r in rows]
    last_id = ids[-1] if ids else after_id

    # DELEGATES THE WINDOW to reindex_articles (2026-08-12, field report: "re-index +
    # prune keywords is taking days ... 1 cpu thread is too slow"). Both functions
    # force-re-index a set of articles through index_article, and only ONE of them ever
    # got the parallel precompute -- which was built on 2026-07-19 for the identical
    # complaint from the import side ("a large restore pinned one CPU core for hours
    # while the other cores sat idle"). This path is what the Settings "Clean up
    # keywords" job runs, so the standalone re-index was single-core BY CONSTRUCTION
    # while an import used every core. Delegating rather than copying the pool in here
    # keeps ONE implementation: it also inherits the pool-deadlock fix, the retry on a
    # transient lock, the no-loss redo after a batch rollback, and the load/precompute/
    # apply split -- a second copy of that would drift, and the drift would be silent.
    #
    # ``last_id`` here is a WATERMARK the caller resumes from: stamping ids[-1] for a page that stopped early would skip
    # every article after the stop point, permanently. So a stop is honoured only at a WINDOW boundary (reindex_articles
    # polls it there, and reports the windows it walked), and the watermark is moved back to the end of the last window
    # walked (row 1032; before it, the job stopped only between pages, which were one window wide).
    reindexed = failed = 0
    stopped = False
    if ids:
        own_stats = stats if stats is not None else {}
        res = reindex_articles(
            session,
            extractor=extractor,
            article_ids=ids,
            commit_batch=commit_batch,
            workers=workers,
            scope=scope,
            stats=own_stats,
            bump_epoch=bump_epoch,
            should_flush=should_flush,
            drain_pool=drain_pool,
            should_stop=should_stop,
        )
        reindexed = int(res.get("reindexed", 0))
        failed = int(res.get("failed", 0))
        walked_ids = int(own_stats.get("windows_walked", 0) or 0) * _PRECOMPUTE_WINDOW
        if should_stop is not None and walked_ids < len(ids):
            stopped = True
            last_id = ids[walked_ids - 1] if walked_ids > 0 else after_id

    remaining = (
        session.query(Article.id).filter(Article.id > last_id).count() if ids else 0
    )
    return {
        "reindexed": reindexed,
        "failed": failed,
        "last_id": last_id,
        "remaining": remaining,
        "done": not stopped and (not ids or remaining == 0),
    }


# --------------------------------------------------------------------------- #
# P1.12 (SCALE_ROADMAP 2026-07-09): the background maintenance passes — counter
# reconcile (measured 86–104 s/pass) and orphan prune (32 s of full counts) at
# 3.06 M keywords — carry an INTERNAL soft deadline + a RESUMABLE watermark, so a
# pass stops cleanly at its budget, persists where it got to (a ``derived_meta``
# row — in the corpus, so it survives restarts and travels with backups), and the
# next pass resumes instead of re-scanning from zero. Partial state is never
# silent: the reconcile stamps ONLY the keywords it verified (the counter
# envelope keeps disclosing ``estimated`` until a sweep completes within the
# freshness window) and both tallies report ``complete``/``resumed_from_id``.
# --------------------------------------------------------------------------- #

RECONCILE_CURSOR_KEY = "counter_reconcile_cursor"
#: When the sweep now under way began at keyword 0 (unix seconds), and, once a sweep reaches the end, that same time as the age
#: of the last whole sweep: its OLDEST verification, never the time it finished (row 424).
RECONCILE_SWEEP_BEGAN_KEY = "counter_reconcile_sweep_began_at"
RECONCILE_SWEPT_KEY = "counter_reconcile_swept_at"
PRUNE_CURSOR_KEY = "orphan_prune_cursor"
# Keyword ids per slice (module-level so tests can shrink them to exercise the resume).
_RECONCILE_SCAN_CHUNK = 50_000
_PRUNE_SCAN_CHUNK = 20_000


def _maint_budget_s(env: str, default: float = 30.0) -> float:
    """The soft per-pass budget in seconds (0 or negative = unbounded)."""
    import os

    try:
        return float(os.getenv(env, str(default)))
    except ValueError:
        return default


def _cursor_get(session: Session, key: str) -> int:
    """The persisted resume watermark (0 = start of the keyword table). Degrades to 0
    on any doubt — a lost cursor only costs a re-scan, never a wrong number."""
    from src.database.models import DerivedMeta

    try:
        raw = session.query(DerivedMeta.value).filter(DerivedMeta.key == key).scalar()
        return int(raw) if raw is not None else 0
    except Exception:  # noqa: BLE001 - a coordination read must never break the pass
        return 0


def _cursor_set(session: Session, key: str, value: int) -> None:
    """Persist the watermark (0 clears it back to 'sweep from the start'). Joins the
    caller's transaction; the caller commits. Best-effort by design."""
    from datetime import UTC, datetime

    from src.database.models import DerivedMeta

    try:
        row = session.get(DerivedMeta, key)
        if row is None:
            session.add(DerivedMeta(key=key, value=str(int(value)), updated_at=datetime.now(UTC)))
        else:
            row.value = str(int(value))
            row.updated_at = datetime.now(UTC)
    except Exception as exc:  # noqa: BLE001 - a coordination write must never break the pass
        log_failure(_LOG, f"maintenance cursor write failed ({key})", exc, level=logging.WARNING)


def prune_orphan_keywords(session: Session, *, chunk: int = 500, budget_s: float | None = None) -> dict:
    """Delete keywords that NO view references — pure garbage collection, never a cap.

    A keyword with ZERO ``KeywordMention`` rows contributes nothing to any analytic
    (every view reads mentions or the counters, which are 0). These accumulate when an
    article is re-indexed/deleted and a term it alone carried drops out — notably after
    the markup re-index drain, where leaked ``<div>``/``font-size`` tokens lose all
    clean mentions. This removes ONLY those inert rows; it never touches a keyword that
    still has mentions, so it is junk-removal, NOT the (rejected) arbitrary cap.

    Curation-safe: a keyword whose ``normalized_term`` is referenced by a family override
    or a super-group member is KEPT even if momentarily mention-less (the user's
    structure must survive). Takes the single-writer gate per CHUNK of deletes (the connection
    first, then the gate); chunked under the 999-variable limit. Counts only — no score.

    P1.12: the scan walks the keyword table in id-ordered SLICES (each slice's orphan
    test is one covering-index range scan of the mentions table — never the old
    whole-table anti-join + full count, the measured 32 s at 3.06 M keywords) under a
    soft DEADLINE (``budget_s``, default ``OO_PRUNE_BUDGET_S`` = 30 s; <= 0 unbounded).
    A pass that hits its budget stops cleanly, persists its watermark (``derived_meta``
    ``orphan_prune_cursor``) and reports ``complete: false``; the next pass RESUMES
    there. Correctness does not depend on the cursor: a keyword skipped this pass is
    simply pruned by a later sweep."""
    import time as _time

    from src.database.models import KeywordFamilyOverride, KeywordSuperGroupMember
    from src.database.segment_delete import SegmentKeywordUse, SourceDeleteRefused
    from src.database.writer import connection_first, write_lock

    budget = budget_s if budget_s is not None else _maint_budget_s("OO_PRUNE_BUDGET_S")
    scan_chunk = _PRUNE_SCAN_CHUNK  # ids per slice (one mention index range scan each)
    t0 = _time.monotonic()

    require_mentions_view(session)  # the orphan test below reads the view (R96)
    after_id = _cursor_get(session, PRUNE_CURSOR_KEY)
    resumed_from = after_id
    # Protect curated structure (overrides / super-group members reference the term).
    curated_terms = {
        t for (t,) in session.query(KeywordFamilyOverride.normalized_term).all()
    } | {
        t for (t,) in session.query(KeywordSuperGroupMember.normalized_term).all()
    }

    scanned = 0
    orphans = 0
    pruned = 0
    kept_curated = 0
    epoch_bumped = False
    complete = False
    refused_segment: int | None = None
    seg_use = SegmentKeywordUse(session)  # every segment, opened once for the pass
    try:
        while True:
            ids = [
                kid
                for (kid,) in session.query(Keyword.id)
                .filter(Keyword.id > after_id)
                .order_by(Keyword.id)
                .limit(scan_chunk)
            ]
            if not ids:
                complete = True
                break
            lo, hi = after_id, ids[-1]
            # Authoritative orphan test for the slice: which of these ids appear in the
            # mentions table (covering (keyword_id, article_id) index range scan — not the
            # counter, which could be momentarily stale).
            mentioned = {
                kid
                for (kid,) in session.query(KeywordMentionRead.keyword_id)
                .filter(KeywordMentionRead.keyword_id > lo, KeywordMentionRead.keyword_id <= hi)
                .distinct()
            }
            candidates = [kid for kid in ids if kid not in mentioned]
            orphans += len(candidates)
            prunable: list[int] = []
            if candidates:
                for i in range(0, len(candidates), 900):
                    batch = candidates[i : i + 900]
                    for kid, term in session.query(Keyword.id, Keyword.normalized_term).filter(
                        Keyword.id.in_(batch)
                    ):
                        if term in curated_terms:
                            kept_curated += 1
                        else:
                            prunable.append(kid)
            # R632: a pruned keyword has no mention, so no count anywhere includes it and the prune leaves the corpus epoch
            # alone (it used to bump it once per pass, which rebuilt the per-day keyword counts and the columnar rollup every
            # 12 h for nothing). It bumps it, failing closed, in the two cases where something derived could still be wrong:
            # a deleted keyword the per-day counts still counted (they were not right), and a deleted keyword id above every
            # id left (SQLite gives that id to the next new keyword, and the rollup's keyword_meta would keep the old term).
            # One hold of the gate PER CHUNK, the connection checked out first: the commit that ends a chunk gives the session's connection
            # back to the pool, so a hold across the chunks took the pool again UNDER the gate for every chunk after the first (a pool
            # timeout with the gate held and the write queue behind it). The ids were decided before the first chunk, and a writer can run
            # between two chunks now, so each chunk asks again, under the gate, which of its ids have a mention since: those are kept, with
            # their tags (a keyword that gained a mention is no longer garbage; deleting it would leave the mention without its keyword).
            for i in range(0, len(prunable), chunk):
                batch = prunable[i : i + chunk]
                try:
                    connection_first(session)
                    with write_lock():
                        gained = {
                            kid
                            for (kid,) in session.query(KeywordMentionRead.keyword_id)
                            .filter(KeywordMentionRead.keyword_id.in_(batch))
                            .distinct()
                        }
                        # R826 stage 4b: a keyword a segment file still uses is not an orphan. Every segment is read, or the
                        # pass stops here with this chunk untouched (SourceDeleteRefused, below): never pruned past one unread.
                        gained |= seg_use.used(batch)
                        batch = [kid for kid in batch if kid not in gained]
                        removed = 0
                        if batch:
                            session.query(KeywordTag).filter(
                                KeywordTag.keyword_id.in_(batch)
                            ).delete(synchronize_session=False)
                            removed = (
                                session.query(Keyword)
                                .filter(Keyword.id.in_(batch))
                                .delete(synchronize_session=False)
                                or 0
                            )
                            from src.analytics import day_counts

                            counted = day_counts.drop_keywords(session, batch)  # R632: in this transaction
                            top = session.query(func.max(Keyword.id)).scalar() or 0
                            # per chunk, not once per pass: a rebuild can run between two chunks at the new epoch, and a
                            # later chunk's case would then land unseen (both cases are rare: counted should be zero, and only
                            # the chunk holding the top ids can pass the second test)
                            if counted or max(batch) > top:
                                from src.analytics.corpus_epoch import bump_corpus_epoch

                                # commits the chunk with it, still under the gate; strict, so a failed bump rolls the chunk
                                # back and raises into the except below (fail closed), and the next chunk tries again
                                bump_corpus_epoch(
                                    session,
                                    reason="prune_orphan_keywords: " + ("counted keyword" if counted else "top keyword id"),
                                    strict=True,
                                )
                                epoch_bumped = True
                        session.commit()
                        pruned += removed  # counted once committed: a chunk a failed bump rolled back pruned nothing
                except SourceDeleteRefused as e:
                    session.rollback()
                    refused_segment = e.seg_no
                    break
                except Exception as exc:  # noqa: BLE001 - one bad chunk must not abort the GC
                    session.rollback()
                    log_failure(_LOG, "orphan-keyword prune chunk failed", exc, level=logging.WARNING)
            if refused_segment is not None:
                break  # the cursor stays before this slice: the next pass reads it again
            scanned += len(ids)
            after_id = hi
            # Persist the watermark WITH the slice (the resume point survives a restart).
            _cursor_set(session, PRUNE_CURSOR_KEY, after_id)
            session.commit()
            if budget > 0 and _time.monotonic() - t0 > budget:
                break  # soft deadline: stop cleanly; the cursor resumes the sweep next pass
    finally:
        seg_use.close()
    if complete:
        _cursor_set(session, PRUNE_CURSOR_KEY, 0)
        session.commit()
    return {
        "keywords": scanned,  # scanned THIS pass (never the old 32 s whole-table count)
        "orphans": orphans,
        "pruned": int(pruned),
        "kept_curated": kept_curated,
        "epoch_bumped": epoch_bumped,
        "complete": complete,
        "resumed_from_id": resumed_from,
        "cursor_id": 0 if complete else after_id,
        "budget_s": budget,
        # R826 stage 4b: the segment the pass could not read; it stopped there with nothing deleted from that chunk on
        "refused_segment": refused_segment,
    }


def backfill_keyword_counters(session: Session) -> dict:
    """Recompute ``Keyword.mention_count`` + ``article_count`` from the live mentions.

    The one-pass authoritative (re)population for an existing corpus — used to seed
    the columns when they are first added, and the repair if the incremental
    maintenance in :func:`index_article` ever drifts. Idempotent: it sets every
    keyword's counters to the live ``SUM(count)`` / ``COUNT(DISTINCT article_id)``
    and ZEROES keywords with no mentions, so a stale counter never lingers. Counts
    only — no score. Returns a small tally.

    ONE SLICE AT A TIME (2026-10-16, write-gate holds). The first version zeroed the whole keyword table, wrote every keyword's counters
    and committed once, so the single-writer gate was held for the whole of it: seconds on a young corpus, and a function of the number
    of keywords on a real one (3 million on the field's store). The keywords are now walked in id-ordered slices of
    ``_RECONCILE_SCAN_CHUNK``, each slice one covering-index range GROUP BY over the mentions and one hold of the gate for its zero
    and its repair (a reader landing between the two would otherwise see the whole slice at zero), committed before the next slice
    begins, so a writer waits for one slice and not for the table. A pass that stops between two slices leaves every earlier slice
    exact and every later one as it was, which is the state the first version left on a crash, with less of it wrong. Unlike
    :func:`reconcile_keyword_counters` this stamps nothing and keeps no watermark: it is the plain repopulation, and what it makes
    exact is not claimed as verified."""
    from sqlalchemy import func

    from src.database.writer import connection_first, write_lock

    after_id = 0
    with_mentions = 0
    while True:
        ids = [
            kid
            for (kid,) in session.query(Keyword.id)
            .filter(Keyword.id > after_id)
            .order_by(Keyword.id)
            .limit(_RECONCILE_SCAN_CHUNK)
        ]
        if not ids:
            break
        lo, hi = after_id, ids[-1]
        # Every keyword id in (lo, hi] is in ``ids`` (consecutive ordered ids), so the range filter is exactly this slice.
        agg = {
            kid: (int(m or 0), int(a or 0))
            for kid, m, a in (
                session.query(
                    KeywordMention.keyword_id,
                    func.sum(KeywordMention.count),
                    func.count(func.distinct(KeywordMention.article_id)),
                )
                .filter(KeywordMention.keyword_id > lo, KeywordMention.keyword_id <= hi)
                .filter(not_quarantined(KeywordMention.article_id))  # R101: a quarantined article counts for nothing
                .group_by(KeywordMention.keyword_id)
            )
        }
        # Gated explicitly and as one unit: ``bulk_update_mappings`` is invisible to both write-gate hooks (C8), and the zero
        # before it IS gated (it fires ``do_orm_execute``), so without this the two halves of one slice ran on opposite sides
        # of the gate. The connection first (the last slice's commit gave it back), then the gate.
        connection_first(session)
        with write_lock():
            session.query(Keyword).filter(Keyword.id > lo, Keyword.id <= hi).update(
                {Keyword.mention_count: 0, Keyword.article_count: 0}, synchronize_session=False
            )
            if agg:
                session.bulk_update_mappings(
                    Keyword,
                    [{"id": kid, "mention_count": m, "article_count": a} for kid, (m, a) in agg.items()],
                )
            session.commit()
        with_mentions += len(agg)
        after_id = hi
    total = session.query(func.count(Keyword.id)).scalar() or 0
    return {"keywords": int(total), "with_mentions": with_mentions}


# How long a reconcile stays trusted as `exact` before the envelope downgrades the
# counters to `estimated` (a rare cascade delete could have drifted them since). The
# incremental maintenance keeps them correct between reconciles, so this is a
# conservative honesty window, not a correctness requirement. OO_COUNTER_FRESH_HOURS.
def _fresh_window_hours() -> int:
    import os

    try:
        return max(1, int(os.getenv("OO_COUNTER_FRESH_HOURS", "24")))
    except ValueError:
        return 24


def _exact_counts(session: Session, mention_filter) -> dict[int, tuple[int, int]]:
    """``{keyword_id: (SUM(count), COUNT(DISTINCT article_id))}`` over the live mentions ``mention_filter`` selects, a
    quarantined article counting for nothing (R101): one covering-index GROUP BY. A keyword absent from it is exactly 0."""
    return {
        int(kid): (int(m or 0), int(a or 0))
        for kid, m, a in (
            session.query(
                KeywordMentionRead.keyword_id,
                func.sum(KeywordMentionRead.count),
                func.count(func.distinct(KeywordMentionRead.article_id)),
            )
            .filter(mention_filter)
            .filter(not_quarantined(KeywordMentionRead.article_id))  # R101: a quarantined article counts for nothing
            .group_by(KeywordMentionRead.keyword_id)
        )
    }


#: How many keyword ids one re-check under the gate reads at a time.
_RECHECK_CHUNK = 500


def _wrong_rows_under_the_gate(session: Session, agg: dict[int, tuple[int, int]], keyword_filter) -> list[dict]:
    """The rows ``keyword_filter`` selects whose stored counters differ from the truth, read with the write gate HELD.

    ``agg`` is the slice's GROUP BY, taken BEFORE the gate (row 424, measured: on 186,000 + 122,000 articles the first
    slice's GROUP BY held the gate 2.9 s, where main's longest hold was 0.9 s, and ingest waits behind every hold). So it
    may predate an ingest that committed while the reconcile waited: a new mention and its counter increment. Every row the
    stored counters disagree with is therefore read again here, under the gate, and only that fresh answer is written. A
    row an ingest moved disagrees with the stale ``agg`` and is re-read, so its write can never undo the ingest; a row that
    agrees is not written at all. It is still STAMPED, and there are two cases where that stamp can be wrong, both left by a write that
    commits inside the window between the GROUP BY and the gate. (1) A row whose stored counters were already off by exactly
    the delta an ingest then committed (stored = truth - c, the ingest adds c to both) agrees with the stale ``agg`` and is
    stamped while still off by that old drift. (2) A write that moves a keyword's mentions WITHOUT moving its counter -- the
    ``ondelete=CASCADE`` delete of an article, the very drift the sweep exists to repair -- leaves the stored counter equal to
    the stale ``agg``, so the row is stamped over the count from before the delete. Row 429 closes (2) for the app's own
    delete paths (source delete, newsletter removal, attach undo): each moves the counters in the delete's own transaction
    through :func:`remove_deleted_articles_from_keyword_counters`, so the stored counter moves with the mentions and the
    row disagrees with the stale ``agg`` and is re-read. A cascade from any other path keeps the bound below. Main had both (its GROUP BY also ran
    before the gate), and reading under the gate closes them only by holding ingest for seconds (measured 2.9 s). Nothing is
    lost by either (no count is written), each needs that write to land inside a window of a slice's GROUP BY, and they are
    bounded only because a stamp is never proof beyond the freshness window: :func:`counter_envelope` reads a stamp older than the window as ``estimated``, and the import
    stage and the idle maintenance both owe a whole sweep once the last one is older than that, which re-reads this row. ``agg`` is updated in place with the re-read values. Must be called inside ``write_lock``."""
    current = {
        int(kid): (int(m or 0), int(a or 0))
        for kid, m, a in session.query(Keyword.id, Keyword.mention_count, Keyword.article_count).filter(keyword_filter)
    }
    suspects = sorted(kid for kid, have in current.items() if have != agg.get(kid, (0, 0)))
    fixes = []
    for i in range(0, len(suspects), _RECHECK_CHUNK):
        part = suspects[i : i + _RECHECK_CHUNK]
        fresh = _exact_counts(session, KeywordMentionRead.keyword_id.in_(part))
        for kid in part:
            want = fresh.get(kid, (0, 0))
            if want == (0, 0):
                agg.pop(kid, None)
            else:
                agg[kid] = want
            if current[kid] != want:
                fixes.append({"id": kid, "mention_count": want[0], "article_count": want[1]})
    return fixes


def reconcile_keyword_counters(
    session: Session,
    *,
    now=None,
    budget_s: float | None = None,
    restart: bool = False,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Recompute the counters EXACTLY from the live mentions, detect drift, and stamp
    ``Keyword.last_reconciled_at`` (Slice 2 — the bounded background reconcile).

    This is the authoritative repair for the rare cascade-delete drift
    (``ondelete=CASCADE`` bypasses the incremental maintenance in :func:`index_article`).
    It is the one place a ``GROUP BY`` over the mentions is paid — OFF the request path
    (the hot endpoints read the counters, never this) — so after a sweep completes the
    counters are proven equal to the canonical store and the honesty envelope can
    disclose them as ``exact``. Counts only, no score. Returns a tally including
    ``drift_repaired`` = how many keyword counters were wrong in the swept range.

    P1.12 (measured 86–104 s/pass at 3.06 M keywords): the sweep walks the keyword table
    in id-ordered SLICES — each slice one covering-index range GROUP BY over the mentions,
    never the whole-table scan — under a soft DEADLINE (``budget_s``, default
    ``OO_RECONCILE_BUDGET_S`` = 30 s; <= 0 unbounded). A pass that hits its budget stops
    cleanly, persists its watermark (``derived_meta`` ``counter_reconcile_cursor``) and
    reports ``complete: false``; the next pass RESUMES there. PARTIAL STATE IS NEVER
    SILENT: only the keywords a pass actually verified get stamped, so
    :func:`counter_envelope` keeps disclosing ``estimated`` until a whole sweep lands
    within the freshness window — half-reconciled counters can never masquerade as
    ``exact`` (the envelope/basis discipline).

    ``should_stop`` is polled after every slice's commit, and a True answer stops the pass
    there exactly as a spent budget does (``complete: false``, ``stopped: true``). The
    deferred drain's closing sweep passes one so an import claiming the machine stops it:
    an unbounded sweep still committing slices on the live file while an import snapshots,
    merges and swaps it can land a file with the marker gone over counters it never
    reconciled (2026-09-27)."""
    import time as _time
    from datetime import UTC, datetime


    require_mentions_view(session)  # the GROUP BYs read the view (R96); made here, before any slice takes the gate
    stamp = now or datetime.now(UTC)
    budget = budget_s if budget_s is not None else _maint_budget_s("OO_RECONCILE_BUDGET_S")
    scan_chunk = _RECONCILE_SCAN_CHUNK
    t0 = _time.monotonic()

    # ``restart`` ignores the durable resume cursor and sweeps from the beginning.
    #
    # THE DEFERRED DRAIN (R22) MUST USE IT, and the reason is not obvious enough to leave
    # to a call site. The cursor exists so a budgeted background pass can continue where
    # it stopped; but a pass that stopped at id 5000 already STAMPED keywords 1..5000 as
    # verified. If a deferred drain then drifts every counter in the corpus and the
    # end-of-drain reconcile merely RESUMES, it sweeps 5000..end, reports `complete`, and
    # leaves 1..5000 drifted while still carrying fresh watermarks -- a false `exact`,
    # which is the precise failure the deferral marker exists to prevent, reintroduced by
    # the optimisation meant to close it.
    after_id = 0 if restart else _cursor_get(session, RECONCILE_CURSOR_KEY)
    resumed_from = after_id
    if after_id == 0:
        # A sweep begins here; committed with the first slice. A pass that resumes keeps the time its sweep began.
        _cursor_set(session, RECONCILE_SWEEP_BEGAN_KEY, int(stamp.timestamp()))
    scanned = 0
    with_mentions = 0
    drift = 0
    complete = False
    stopped = False
    while True:
        ids = [
            kid
            for (kid,) in session.query(Keyword.id)
            .filter(Keyword.id > after_id)
            .order_by(Keyword.id)
            .limit(scan_chunk)
        ]
        if not ids:
            complete = True
            break
        lo, hi = after_id, ids[-1]
        # Repair the slice: stamp everything in range (a never-mentioned keyword is also
        # "verified 0 as of now"), and rewrite only the keywords whose counters were wrong.
        #
        # ONLY THE WRONG ROWS ARE REWRITTEN (row 424, 2026-11-25). The slice used to zero every
        # keyword and then set every keyword that has mentions back, one UPDATE per row: 400,000
        # single-row writes for a 400,000-keyword table whose counters were almost all already
        # right, and most of the stage's time (measured: the GROUP BY was 2.3 s of an 11.5 s
        # sweep). The stamp is one range UPDATE, and the rows the drift scan above found wrong
        # get their exact values; every other row already holds them. The end state is the
        # same row for row, and no reader can see a zeroed keyword any more.
        #
        # GATED AS ONE UNIT (C8 sweep): the Query.update() below IS gated on its own (it
        # fires do_orm_execute) but bulk_update_mappings is invisible to BOTH write-gate
        # hooks, so without this the stamp and the repair ran on opposite sides of the gate
        # (before row 424 the first half zeroed the slice, and a reader landing between
        # them saw every keyword in it at zero). The gate is reentrant per thread, so the
        # inner acquisitions are no-ops. The connection first (the last slice's commit gave it back), then the gate.
        from src.database.writer import connection_first, write_lock

        #
        # THE COMPARE IS INSIDE THE GATE (row 424): a compare-then-write must not let a concurrent ingest land a count
        # between the GROUP BY and the write, or the write would put back the count from before it. The GROUP BY itself
        # runs before the gate (it is the long part), and every row it disagrees with is read again under the gate before
        # anything is written (_wrong_rows_under_the_gate). Every keyword id in (lo, hi] is in `ids` (consecutive ordered
        # ids), so the range filter is exactly this slice.
        agg = _exact_counts(session, (KeywordMentionRead.keyword_id > lo) & (KeywordMentionRead.keyword_id <= hi))
        connection_first(session)
        with write_lock():
            fixes = _wrong_rows_under_the_gate(session, agg, (Keyword.id > lo) & (Keyword.id <= hi))
            drift += len(fixes)
            session.query(Keyword).filter(Keyword.id > lo, Keyword.id <= hi).update(
                {Keyword.last_reconciled_at: stamp},
                synchronize_session=False,
            )
            if fixes:
                session.bulk_update_mappings(Keyword, fixes)
            scanned += len(ids)
            with_mentions += len(agg)
            after_id = hi
            # Persist the watermark WITH the slice's repair (one commit; the resume point
            # survives an app restart and travels with the corpus).
            _cursor_set(session, RECONCILE_CURSOR_KEY, after_id)
            session.commit()
        if should_stop is not None and should_stop():
            stopped = True
            break  # asked to yield: stop at this slice boundary, like a spent budget
        if budget > 0 and _time.monotonic() - t0 > budget:
            break  # soft deadline: stop cleanly; the stamps above disclose the partial
    if complete:
        _cursor_set(session, RECONCILE_CURSOR_KEY, 0)
        _cursor_set(session, RECONCILE_SWEPT_KEY, _cursor_get(session, RECONCILE_SWEEP_BEGAN_KEY) or int(stamp.timestamp()))
        session.commit()
    return {
        "keywords": scanned,  # scanned THIS pass (a sweep may span several passes)
        "with_mentions": with_mentions,
        "drift_repaired": int(drift),
        "as_of": stamp.isoformat(timespec="seconds"),
        "complete": complete,
        "stopped": stopped,
        "resumed_from_id": resumed_from,
        "cursor_id": 0 if complete else after_id,
        "budget_s": budget,
    }


def whole_sweep_is_fresh(session: Session, *, now=None) -> bool:
    """Whether a whole-corpus sweep has landed whose oldest verification is inside the freshness window (row 424).

    :func:`counter_envelope` reads only the keywords whose counter is above 0, so a keyword stored at 0 over real mentions --
    the drift imports left before the 2026-07-29 ruling -- is invisible to it. Only a whole sweep reaches that keyword, so the
    import stage skips its insurance sweep only when the envelope is exact AND this says one landed recently."""
    from datetime import UTC, datetime

    began = _cursor_get(session, RECONCILE_SWEPT_KEY)
    if began <= 0:
        return False
    now = now or datetime.now(UTC)
    return now.timestamp() - began < _fresh_window_hours() * 3600


def reconcile_counters_after_import(session: Session, article_ids: list[int] | None, *, now=None) -> dict:
    """The import's keyword-counter reconcile (row 424): the imported articles' keywords first, the insurance sweep when owed.

    ``article_ids`` are every article the swap brought in, or ``None`` when the group could not be derived. Routes:

    * ``None``, or an import over a quarter of the corpus: the budgeted whole-corpus sweep, as the stage always ran. A large
      import mentions most of the vocabulary (measured: 122,000 articles into 186,000 touched 302,390 of 376,872 keywords),
      and there the sweep's range reads beat the scoped pass's id lists (5.4 s against 9.7 s).
    * otherwise :func:`reconcile_keyword_counters_for_articles`, then the sweep from its durable cursor with what is left of
      the SAME budget, unless the counters are exact afterwards and :func:`whole_sweep_is_fresh`. A budget already spent skips
      the sweep and says so; it is never handed a value at or below 0, which would make it unbounded."""
    import time as _time

    from sqlalchemy import func

    t0 = _time.monotonic()
    total = int(session.query(func.count(Article.id)).scalar() or 0)
    if article_ids is None or len(article_ids) * 4 > total:
        out = reconcile_keyword_counters(session, now=now)
        out["scope"] = "the whole-corpus sweep: " + (
            "the batches this swap brought in could not be derived"
            if article_ids is None
            else "the import is over a quarter of the corpus"
        )
        return out
    budget = _maint_budget_s("OO_RECONCILE_BUDGET_S")
    out = reconcile_keyword_counters_for_articles(session, article_ids, now=now, budget_s=budget)
    if counter_envelope(session, now=now).is_exact() and whole_sweep_is_fresh(session, now=now):
        out["sweep"] = {"skipped": "the counters are exact and a whole sweep is recent"}
        return out
    if budget <= 0:
        out["sweep"] = reconcile_keyword_counters(session, now=now, budget_s=0)  # unbounded, as the budget says
        return out
    left = budget - (_time.monotonic() - t0)
    if left <= 0:
        out["sweep"] = {"skipped": "the budget was spent on the imported keywords"}
    else:
        out["sweep"] = reconcile_keyword_counters(session, now=now, budget_s=left)
    return out


#: How many article ids one ``IN`` list carries when the scoped reconcile below gathers the keywords those articles mention,
#: and how many keyword ids one of its exact ``GROUP BY`` reads covers. Both stay far under SQLite's bound-parameter limit.
_SCOPED_ARTICLE_CHUNK = 5_000
_SCOPED_KEYWORD_CHUNK = 2_000
#: The shortest run of consecutive article ids read as one ``BETWEEN`` range rather than added to an ``IN`` list.
_SCOPED_RUN_MIN = 64


def reconcile_keyword_counters_for_articles(
    session: Session,
    article_ids: Iterable[int],
    *,
    now=None,
    budget_s: float | None = None,
) -> dict:
    """Reconcile EXACTLY the keywords the given articles mention, and nothing else (row 424).

    The import's merge stage changes the counters only through the articles it brings in (the merged keywords land at 0,
    and a carried article's mentions add their own deltas), so after an import the keywords that can carry a fresh error
    are the keywords those articles mention. This recomputes each of them with the same arithmetic as
    :func:`reconcile_keyword_counters` -- ``SUM(count)`` and ``COUNT(DISTINCT article_id)`` over ALL of the keyword's live,
    unquarantined mentions, not only the imported ones (R101) -- then stamps them and rewrites the ones that were wrong,
    as one gated unit per chunk. A keyword it touches ends with exactly the counters and stamp the whole-corpus sweep would give it, and a
    keyword it does not touch keeps its counters and its stamp, so :func:`counter_envelope` stays as honest as before:
    drift that was already elsewhere is still disclosed as ``estimated`` until a whole sweep lands.

    The cost is the touched keywords' own mentions (an index range each on ``ix_mention_covering``) rather than every
    mention in the corpus. It never moves the sweep's resume cursor. ``budget_s`` (default ``OO_RECONCILE_BUDGET_S``;
    0 or negative = unbounded) stops it between chunks, reporting ``complete: false``; a keyword it did not reach keeps
    the counter its incremental maintenance gave it, which is the state every import before this one left."""
    import time as _time
    from datetime import UTC, datetime

    from src.database.writer import connection_first, write_lock

    stamp = now or datetime.now(UTC)
    budget = budget_s if budget_s is not None else _maint_budget_s("OO_RECONCILE_BUDGET_S")
    t0 = _time.monotonic()

    aids = sorted({int(a) for a in article_ids})
    # Every keyword the articles mention, quarantined or not: a quarantined article's keyword is still one whose counter
    # this import could have moved, and the GROUP BY below is what leaves the quarantined mention out.
    #
    # An import's articles are appended, so their ids come in long consecutive runs. A run is read as one BETWEEN range,
    # which SQLite answers from a covering (article_id, keyword_id) index in one pass; an IN list of the same ids took it
    # to the non-covering index and a row lookup per mention (measured: 6.6 s against 1.6 s for 122,000 articles). The
    # ids outside a long run still go in IN lists.
    require_mentions_view(session)  # the gathering and the GROUP BYs read the view (R96), before any gate is taken
    kid_set: set[int] = set()
    loose: list[int] = []

    def _gather(cond) -> None:
        kid_set.update(int(k) for (k,) in session.query(KeywordMentionRead.keyword_id).filter(cond).distinct())

    i = 0
    while i < len(aids):
        j = i
        while j + 1 < len(aids) and aids[j + 1] == aids[j] + 1 and j + 1 - i < _SCOPED_ARTICLE_CHUNK:
            j += 1
        if j - i + 1 >= _SCOPED_RUN_MIN:
            _gather(KeywordMentionRead.article_id.between(aids[i], aids[j]))
        else:
            loose.extend(aids[i : j + 1])
        i = j + 1
    for i in range(0, len(loose), _SCOPED_ARTICLE_CHUNK):
        _gather(KeywordMentionRead.article_id.in_(loose[i : i + _SCOPED_ARTICLE_CHUNK]))
    kids = sorted(kid_set)

    reconciled = 0
    with_mentions = 0
    drift = 0
    complete = True
    for i in range(0, len(kids), _SCOPED_KEYWORD_CHUNK):
        if i and budget > 0 and _time.monotonic() - t0 > budget:
            complete = False
            break
        part = kids[i : i + _SCOPED_KEYWORD_CHUNK]
        # One gated unit, as in the sweep: the stamp fires do_orm_execute but bulk_update_mappings is invisible to both
        # write-gate hooks (C8). The GROUP BY runs before the gate and every row it disagrees with is read again under it,
        # so an ingest landing in between is never undone. Only the wrong rows are rewritten. The connection, then the gate.
        agg = _exact_counts(session, KeywordMentionRead.keyword_id.in_(part))
        connection_first(session)
        with write_lock():
            fixes = _wrong_rows_under_the_gate(session, agg, Keyword.id.in_(part))
            drift += len(fixes)
            session.query(Keyword).filter(Keyword.id.in_(part)).update(
                {Keyword.last_reconciled_at: stamp}, synchronize_session=False
            )
            if fixes:
                session.bulk_update_mappings(Keyword, fixes)
            session.commit()
        reconciled += len(part)
        with_mentions += len(agg)
    return {
        "scope": "keywords the imported articles mention",
        "articles": len(aids),
        "keywords_in_scope": len(kids),
        "keywords": reconciled,
        "with_mentions": with_mentions,
        "drift_repaired": int(drift),
        "as_of": stamp.isoformat(timespec="seconds"),
        "complete": complete,
        "budget_s": budget,
    }


def reconcile_source_counters(
    session: Session, *, now=None, source_ids: Iterable[int] | None = None
) -> dict:
    """Recompute ``Source.article_count`` EXACTLY from articles (one ``GROUP BY source_id``)
    and stamp ``counter_reconciled_at`` (S6). The authoritative repair + initial population
    for the maintained per-source counter that ``source_io/sources`` + the reader read instead
    of a live per-source ``COUNT(*)``.

    NEVER a ``keyword_mentions -> articles`` join (the codec column-order trap): it counts on
    the indexed ``Article.source_id`` only. Counts only, no score.

    **THE DOCSTRING USED TO SAY "CHEAP by design: sources are few (hundreds-thousands)".
    THERE ARE 86,470, AND THIS TOOK 32 MINUTES** inside the import's corpus-epoch bump
    (finding F6). The cost was never the ``GROUP BY``: it was loading every ``Source`` as an
    ORM object and assigning to all of them, so ``commit()`` flushed 86,470 UPDATE statements
    through the SQLCipher codec while holding the single write gate.

    TWO THINGS CHANGED, and only the first is a behaviour change:

    * ``source_ids`` SCOPES it (ruling R25). An import knows which sources it touched, and
      the ones it did not touch cannot have drifted from it. Unscoped remains the
      authoritative whole-corpus repair -- the scheduler's maintenance pass still calls it
      that way -- so nothing loses its periodic exact verification.
    * The write is now a bulk update of the rows that are actually being verified, rather
      than an ORM object per source.

    **A SCOPED RUN STAMPS ONLY WHAT IT VERIFIED, WHICH IS THE POINT.** Stamping a source this
    call never looked at would be a false freshness claim, and ``source_counter_envelope``
    reads exactly that stamp to say ``exact`` vs ``estimated``. An untouched source keeps its
    older stamp and is honestly reported as older. ``scope`` is returned so a caller can say
    which it ran.
    """
    from datetime import UTC, datetime

    from sqlalchemy import func

    from src.database.writer import connection_first, write_lock

    stamp = now or datetime.now(UTC)
    wanted: list[int] | None = None
    if source_ids is not None:
        # Deduplicated and ordered so the UPDATE order is deterministic (a stable order is
        # one fewer thing that can differ between two runs of the same import).
        wanted = sorted({int(s) for s in source_ids})
        if not wanted:
            return {
                "sources": 0,
                "drift_repaired": 0,
                "reconciled_at": stamp.isoformat(),
                "scope": "scoped",
                "scoped_to": 0,
            }

    # The highest article id this count is taken at or above: read BEFORE the count, so an article
    # added while it runs has a higher id and is picked up by the next catch-up rather than missed.
    top_id = int(session.query(func.max(Article.id)).scalar() or 0) if wanted is None else None
    taken_at = datetime.now(UTC)
    # A scoped run reads in chunks: one IN list of every source a long catch-up names can pass
    # SQLite's bound-variable limit (32,766), and a raised count would skip the whole repair.
    chunks: list[list[int] | None] = (
        [None] if wanted is None else [wanted[i : i + _SOURCE_ID_CHUNK] for i in range(0, len(wanted), _SOURCE_ID_CHUNK)]
    )
    live: dict[int, int] = {}
    pairs: list[tuple[int, int | None]] = []
    for chunk in chunks:
        counts = session.query(Article.source_id, func.count(Article.id))
        current = session.query(Source.id, Source.article_count)
        if chunk is not None:
            counts = counts.filter(Article.source_id.in_(chunk))
            current = current.filter(Source.id.in_(chunk))
        live.update({sid: cnt for sid, cnt in counts.group_by(Article.source_id).all()})
        pairs.extend((int(sid), have) for sid, have in current.all())

    rows: list[dict] = []
    drift = 0
    for sid, have in pairs:
        want = int(live.get(sid, 0))
        if have != want:  # includes NULL -> a first population counts as drift
            drift += 1
        rows.append({"id": sid, "article_count": want, "counter_reconciled_at": stamp})

    if rows:
        # Gated EXPLICITLY: ``bulk_update_mappings`` is invisible to both write-gate hooks
        # (the recorded C8 note; the same reason the language backfill takes the lock by
        # hand a few hundred lines below).
        connection_first(session)
        with write_lock():
            session.bulk_update_mappings(Source, rows)
            if top_id is not None:  # a whole-corpus count covers every article up to here
                _cursor_set(session, SOURCE_COUNTER_WATERMARK_KEY, top_id)
                _cursor_set(session, SOURCE_COUNTER_WATERMARK_AT_KEY, int(taken_at.timestamp()))
            session.commit()

    return {
        "sources": len(rows),
        "drift_repaired": drift,
        "reconciled_at": stamp.isoformat(),
        "scope": "scoped" if wanted is not None else "all",
        **({"scoped_to": len(wanted)} if wanted is not None else {}),
    }


#: The highest article id every source counter has been recounted over (``derived_meta``).
SOURCE_COUNTER_WATERMARK_KEY = "source_counter_article_watermark"
#: When that count was taken (epoch seconds, ``derived_meta``): the second half of the catch-up's range.
SOURCE_COUNTER_WATERMARK_AT_KEY = "source_counter_article_watermark_at"
#: How far before the last count the ``created_at`` half of the range reaches back. ``created_at`` is set
#: in Python before the row commits, so an article stamped just before a count can commit just after it.
SOURCE_COUNTER_CREATED_MARGIN = 15 * 60
#: Source ids per IN list in a scoped reconcile (well under SQLite's 32,766 bound variables).
_SOURCE_ID_CHUNK = 900


#: Row 1117: the created_at half of the catch-up, read through ``idx_article_created_at``.
_SOURCES_CREATED_SINCE = (
    "SELECT DISTINCT source_id FROM articles INDEXED BY idx_article_created_at "
    "WHERE created_at > :since AND id <= :top AND source_id IS NOT NULL"
)


def _sources_created_since(session: Session, since: datetime, top: int) -> set[int]:
    """The sources of the articles created after ``since`` with an id at or below ``top``.

    Row 1117 (crash bundle 2026-12-16: the pass-end "source-counters" phase ran 37 to 52 minutes). Asked through the ORM,
    the planner served this with ``SCAN articles USING INDEX idx_article_source_id`` (it saves the DISTINCT a sort) and
    read every article ROW to test ``created_at``, which sits after ``content`` in the record: the whole table, overflow
    pages included, through the codec, at every pass end. Measured on a 975 MB plaintext store (150,000 articles of
    6,000 characters, 300 sources, 200 articles in the window, 8 MB page cache, no mmap; ``/proc/self/io`` rchar):
    1,242.7 MB and 547 ms, against 0.4 MB and under 1 ms forced onto ``idx_article_created_at``. Same sources.

    Forced, the scan is the window's range of the date index, and each article in it costs one read of the start of its
    record (``source_id`` comes before ``content``). Once a watermark exists the window is the articles added since the
    last count (plus the margin), so the cost follows them, not the library; on the first catch-up of a store the window
    reaches back to the oldest counter stamp, still a range of the date index. A store without the index (a boot heal not yet run) would fail the prepare, so the schema is asked
    first and such a store runs the old statement, slower, with the same answer (as ``source_article_counts`` does)."""
    from src.analytics.source_article_counts import _have

    if _have(session, "idx_article_created_at"):
        param = bindparam("since", since, type_=Article.__table__.c.created_at.type)
        found = session.execute(text(_SOURCES_CREATED_SINCE).bindparams(param), {"top": int(top)}).scalars()
        return {int(sid) for sid in found if sid is not None}
    old = (
        session.query(Article.source_id)
        .filter(Article.created_at > since, Article.id <= top, Article.source_id.isnot(None))
        .distinct()
    )
    return {int(sid) for (sid,) in old if sid is not None}


#: Row 1117: the first catch-up's starting id, read from ``idx_article_created_at`` alone.
_LAST_ID_CREATED_BY = "SELECT max(id) FROM articles INDEXED BY idx_article_created_at WHERE created_at <= :since"


def _last_id_created_by(session: Session, since: datetime) -> int:
    """The highest id of an article created at or before ``since`` (0 if none).

    Asked through the ORM this is a walk down the rowid from the newest article, decoding each record up to
    ``created_at`` (after ``content``) until one is old enough: on a store whose oldest counter stamp is weeks old, weeks
    of whole records. Forced onto the date index it reads index entries only (the index carries the id). It runs once
    per store, on the first catch-up; the same guard as :func:`_sources_created_since` keeps a store without the index
    on the old statement."""
    from src.analytics.source_article_counts import _have

    if _have(session, "idx_article_created_at"):
        param = bindparam("since", since, type_=Article.__table__.c.created_at.type)
        return int(session.execute(text(_LAST_ID_CREATED_BY).bindparams(param)).scalar() or 0)
    return int(session.query(func.max(Article.id)).filter(Article.created_at <= since).scalar() or 0)


def catch_up_source_counters(session: Session) -> dict:
    """Recount ``Source.article_count`` for the sources that gained articles since the last count.

    WHY (field test 2026-11-14, report 5.5, open-on-main row 75): no write path maintains the
    counter; only :func:`reconcile_source_counters` sets it, and that runs in the scheduler's
    collector-IDLE window, which a machine that collects continuously almost never gets (the
    window is yielded with ``collect_pass_owns_lock``). On the field instances it had last run
    hours before the export, so every source that kept collecting read low, the Wikipedia
    editions most (their stream adds articles all day). This runs at the end of each collection
    pass and recounts only the sources that gained an article since the last count: two indexed
    range scans (article id, created_at), one indexed count per source they name, one short gated
    write.

    The range has two halves: ids above the watermark, and articles created after the last count
    (less a margin). The second catches a reused id, since ``articles.id`` has no AUTOINCREMENT and
    an insert after the newest rows are deleted takes an id at or below the watermark. The first
    call on a store with no watermark starts from the oldest counter stamp, so it catches up what
    the idle count missed without recounting every source. A deletion with no insert after it, or
    an article moved to another source, is left to the whole-corpus reconcile, which still runs in
    the idle window and resets the watermark. Never raises; counts only.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func

    try:
        taken_at = datetime.now(UTC)
        top = int(session.query(func.max(Article.id)).scalar() or 0)
        mark = _cursor_get(session, SOURCE_COUNTER_WATERMARK_KEY)
        mark_at = _cursor_get(session, SOURCE_COUNTER_WATERMARK_AT_KEY)
        margin = timedelta(seconds=SOURCE_COUNTER_CREATED_MARGIN)
        start = "watermark"
        if mark <= 0 or mark_at <= 0:
            oldest = session.query(func.min(Source.counter_reconciled_at)).scalar()
            if oldest is None:
                # never counted: the readers count live (a NULL counter), so there is nothing stale yet
                return {"skipped": "never-reconciled"}
            since = oldest.replace(tzinfo=None) - margin
            mark = _last_id_created_by(session, since)
            start = "oldest-stamp"
        else:
            since = datetime.fromtimestamp(mark_at, UTC).replace(tzinfo=None) - margin
        # Two halves, each an indexed range scan. Ids above the mark catch an import that keeps an old
        # created_at; created_at after the last count catches a REUSED id (articles.id has no
        # AUTOINCREMENT, so after the newest rows are deleted the next inserts take ids at or below
        # the mark, and an id range alone would never see them).
        by_id = session.query(Article.source_id).filter(Article.id > mark, Article.id <= top)
        touched_set = {int(sid) for (sid,) in by_id.filter(Article.source_id.isnot(None)).distinct()}
        touched_set.update(_sources_created_since(session, since, top))
        touched = sorted(touched_set)
        if not touched and top == mark:
            return {"sources": 0, "after_id": mark, "start": start}
        out = reconcile_source_counters(session, source_ids=touched) if touched else {"sources": 0}
        from src.database.writer import connection_first, write_lock

        connection_first(session)
        with write_lock():
            _cursor_set(session, SOURCE_COUNTER_WATERMARK_KEY, top)
            _cursor_set(session, SOURCE_COUNTER_WATERMARK_AT_KEY, int(taken_at.timestamp()))
            session.commit()
        return {**out, "after_id": mark, "up_to_id": top, "start": start}
    except Exception as exc:  # noqa: BLE001 - a pass tail must never break; the idle reconcile still runs
        log_failure(_LOG, "source counter catch-up failed; the idle reconcile still runs", exc, level=logging.WARNING)
        session.rollback()
        return {"skipped": "error"}


def source_counter_envelope(session: Session, source, *, fresh_within_hours: float = 24.0) -> dict:
    """The honesty envelope ``{value, basis, as_of, n, method}`` for ONE source's article count.

    Reads the maintained counter; a NULL counter (never reconciled) FALLS BACK to a live
    ``COUNT(*)`` on the indexed ``Article.source_id`` (``basis: "live"`` — never wrong, just
    computed now). A populated counter is ``exact`` within the freshness window, else
    ``estimated`` (stale but disclosed with its ``as_of``). No score.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func

    if source.article_count is None:
        n = int(
            session.query(func.count(Article.id))
            .filter(Article.source_id == source.id)
            .scalar()
            or 0
        )
        return {"value": n, "basis": "live", "as_of": None, "n": n,
                "method": "live COUNT(*) on Article.source_id (counter not yet reconciled)"}
    ra = source.counter_reconciled_at
    fresh = False
    as_of = None
    if ra is not None:
        aware = ra if ra.tzinfo is not None else ra.replace(tzinfo=UTC)
        as_of = aware.isoformat()
        fresh = (datetime.now(UTC) - aware) < timedelta(hours=fresh_within_hours)
    val = int(source.article_count)
    return {"value": val, "basis": "exact" if fresh else "estimated", "as_of": as_of, "n": val,
            "method": "maintained per-source article counter (reconciled from Article.source_id)"}


# S4.2: how many mentions one chunk of the language-signature scan reads before
# closing its cursor and releasing the WAL read-mark. 20 000 preserves the row
# volume the previous `yield_per(20000)` used; the change is that the cursor is
# CLOSED between chunks rather than held for the whole ~9.3 M-row scan.
_LANG_SCAN_CHUNK = 20_000

#: Language corrections written per hold of the write gate. A first run after an
#: upgrade can correct hundreds of thousands of keywords; one bulk write of all of them
#: held every correction in memory at once (measured ~1.5 KB each, mappings included)
#: and held the gate against the collectors for the whole write.
_LANG_UPDATE_BATCH = 5_000

#: Keyword ids the vote tally keeps in its two arrays (5 bytes per id up to the highest
#: id seen). A keyword id past this goes to the dict instead, so a sparse id space can
#: never size an array.
_VOTE_DENSE_IDS = 1 << 25


class _LanguageVotes:
    """How many of each keyword's mentions vote for each language, held compactly.

    It was a ``dict[int, dict[str, int]]``: about 300 bytes per keyword (an int key, a
    one-entry dict, and the language string sqlite3 hands back as a new object per row),
    which is 876 MB of Python objects at the 2.98 M keywords of the 2026-09-26 crash
    bundle, all held until the pass ends. Most keywords are voted on in ONE language
    (72% of that corpus's keywords appear in a single article), so a keyword's first
    language and its vote count live in two arrays indexed by keyword id, the layout
    :class:`~src.analytics.article_lang_map.ArticleLanguageMap` uses for articles. Only a
    keyword that meets a SECOND language (or a code past the 255 slots) gets a dict.
    """

    def __init__(self) -> None:
        self._codes: list[str] = []  # slot k (1..255) -> self._codes[k - 1]
        self._code_of: dict[str, int] = {}
        self._first = bytearray()  # keyword id -> slot of its first language; 0 = no vote
        self._count = array("I")  # keyword id -> votes for that first language
        self._mixed: dict[int, dict[str, int]] = {}
        #: Keywords with at least one vote (what ``len(dist)`` counted).
        self.keywords = 0

    def _slot(self, lang: str) -> int:
        slot = self._code_of.get(lang)
        if slot is None:
            if len(self._codes) >= 255:
                return 0
            self._codes.append(lang)
            slot = self._code_of[lang] = len(self._codes)
        return slot

    def add(self, kid: int, lang: str) -> None:
        mixed = self._mixed.get(kid)
        if mixed is not None:
            mixed[lang] = mixed.get(lang, 0) + 1
            return
        slot = self._slot(lang)
        first = self._first[kid] if 0 <= kid < len(self._first) else 0
        if first == 0:
            self.keywords += 1
            if slot == 0 or not 0 <= kid < _VOTE_DENSE_IDS:
                self._mixed[kid] = {lang: 1}
                return
            if kid >= len(self._first):
                grow = max(kid + 1 - len(self._first), len(self._first))
                self._first.extend(bytes(grow))
                self._count.frombytes(bytes(grow * self._count.itemsize))
            self._first[kid] = slot
            self._count[kid] = 1
        elif first == slot:
            self._count[kid] += 1
        else:
            # A second language: from here on this keyword keeps its whole distribution.
            self._mixed[kid] = {self._codes[first - 1]: self._count[kid], lang: 1}
            self._first[kid] = 0
            self._count[kid] = 0

    def get(self, kid: int) -> dict[str, int] | None:
        """The keyword's votes as ``{language: count}``, or ``None`` if it has none."""
        mixed = self._mixed.get(kid)
        if mixed is not None:
            return mixed
        if 0 <= kid < len(self._first):
            first = self._first[kid]
            if first:
                return {self._codes[first - 1]: self._count[kid]}
        return None


def _write_keyword_updates(session: Session, updates: list[dict]) -> None:
    """Write one batch of keyword corrections by primary key under the single-writer gate, and commit it.

    ``bulk_update_mappings`` fires NEITHER ``before_flush`` NOR ``do_orm_execute``, so it reaches SQLite outside the gate unless it is
    taken by hand (C8, the long note on :func:`_write_keyword_languages`). The caller hands it at most ``_LANG_UPDATE_BATCH`` rows, which
    is what bounds the hold."""
    from src.database.writer import connection_first, write_lock

    connection_first(session)
    with write_lock():
        session.bulk_update_mappings(Keyword, updates)
        session.commit()


def _write_keyword_languages(session: Session, updates: list[dict]) -> None:
    """Write one batch of keyword-language corrections under the single-writer gate.

    C8 root cause (2026-09-11, confirmed by reproduction): ``bulk_update_mappings`` is a
    LEGACY bulk-ORM operation that writes through ``session_transaction.connection(...)``
    directly (``sqlalchemy.orm.bulk_persistence._bulk_update`` ->
    ``persistence._emit_update_statements``) rather than through ``Session.execute()`` --
    so it fires NEITHER ``before_flush`` NOR ``do_orm_execute``, the two hooks
    ``src.database.writer.register_write_gate`` relies on to take the single-writer gate.
    Unlike ``Query.delete()``/``Query.update()`` (which DO fire ``do_orm_execute`` and are
    covered by tests/test_write_gate.py), this call reaches SQLite completely outside the
    gate. Reproduced directly: two threads, one holding the gate+SQLite write lock past
    ``busy_timeout``, the other calling this exact ``bulk_update_mappings`` shape, raised
    a raw ``sqlite3.OperationalError: database is locked`` on every run — which is why the
    field bundle showed ``auto_cleanup.last_tally.language`` fail deterministically while
    its sibling steps (ordinary ORM writes, correctly gated) did not. Fixed the same way
    the file's own raw-write callers do it (``write_lock()``, e.g.
    ``prune_orphan_keywords``): take the gate explicitly around the bulk write.
    """
    from src.database.writer import connection_first, write_lock

    connection_first(session)
    with write_lock():
        session.bulk_update_mappings(Keyword, updates)
        # Savepoint-aware for the same reason the scan loop is: a tail commit here would
        # close a caller-owned savepoint, which is the recorded "a store helper that
        # commits internally" defect. Neither caller nests this today; the guard is what
        # keeps it safe if one does.
        if session.in_nested_transaction():
            session.flush()
        else:
            session.commit()


def reconcile_keyword_language(
    session: Session,
    *,
    min_articles: int = 2,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """Set ``Keyword.language`` to the MAJORITY language of its mentions -- the cache
    Q414 = a turned the first-write-wins column into (keyword-engine P4.2; the 16% /
    40%-of-head mismatch). A background pass, mirroring :func:`reconcile_keyword_counters`:
    off the request path, counts only, no score.

    THE VOTE IS THE MENTION'S OWN LANGUAGE (Q413 = a, Q414 = a, 2026-09-15). Each mention
    row carries its article's normalised language since PR #1148, so the vote is read off
    the mention table itself -- one table, no join. A mention written BEFORE that column
    existed reads NULL (the migration deliberately did no backfill), and for it the vote
    is its article's language resolved exactly as ``index_article`` would have written it
    (:class:`~src.analytics.article_lang_map.ArticleLanguageMap`: the asserted language,
    else the deduced one, normalised). That is not a second source of truth: it is the
    same value, read from where it still lives until a re-index copies it onto the row.
    The map is built LAZILY, on the first such mention, so a corpus whose mentions all
    carry a language never reads the articles table at all. A mention whose article has
    no language either way is not a vote -- never the ``"en"`` extraction assumption.

    A correction happens only on a CLEAR majority (``> half`` of the keyword's votes)
    backed by ``>= min_articles`` distinct articles, so a single stray article never flips
    a tag. There is exactly one mention per ``(keyword, article)`` (the unique index), so a
    per-(keyword, language) row COUNT already equals COUNT(DISTINCT article_id).

    ONE SPELLING PER LANGUAGE. The votes are normalised codes, and the pass before this one
    wrote the raw ``<html lang>`` value (``en-US``). Rewriting ``en-US`` to ``en`` is a real
    write but not a language change, so it is counted apart as ``respelled`` rather than
    inflating ``relanguaged`` -- a report that called the first run's spelling clean-up
    "hundreds of thousands of keywords changed language" would misstate what it did.

    PERF (the SQLCipher codec column-order trap, ledger): NEVER the per-row
    ``keyword_mentions -> articles`` join. The mention scan reads only the mention table,
    and the fallback map is one covering-index scan.

    ``should_stop`` lets a pausable job end the pass between chunks: it then returns
    ``complete: False`` and WRITES NOTHING, because a majority over part of the table is
    not a majority. Keywords whose mentions are ALL unknown-language ("?") are LEFT as-is --
    the query-time ``global_stopwords`` already routes every keyword (incl. unknown-language)
    through the English + all-language stoplist. Returns a small tally."""
    from src.analytics.article_lang_map import ArticleLanguageMap
    from src.database.query import keyset_scan

    # 1) per-keyword language distribution (count == distinct articles, one mention per
    # (keyword, article)), streamed to bound RAM. The ROWS are bounded by the chunk; the
    # TALLY is bounded by keeping it compact (:class:`_LanguageVotes`).
    # S4.2: a keyset loop that CLOSES between chunks, not one `yield_per` scan.
    # This pass runs from the background re-index job, and a single streamed scan
    # over ~9.3 M mentions held one WAL read-mark for its whole duration -- which
    # is what starves `PRAGMA wal_checkpoint`, so the WAL grew for as long as the
    # job ran.
    #
    # WHAT RELEASES THE MARK HERE, stated precisely because the neighbouring
    # comment in build_keyword_daily is easy to over-read: each batch is its own
    # bounded query fully drained by `fetchall()`, and the LIMIT means the
    # statement reaches natural completion, which is what resets the cursor. The
    # registry's close-never-merely-commit finding is about `fetchmany()` on a
    # PARTIALLY drained Result -- there, a commit with the cursor still open
    # genuinely does not release the mark. The explicit `close()` below is belt,
    # not the mechanism: a mutation that removes it changes nothing observable,
    # which was measured rather than assumed.
    #
    # THE TRADE, stated rather than hidden: releasing between chunks gives up the
    # single consistent snapshot the old scan had, so a concurrent re-index can be
    # seen partly before and partly after. That is acceptable HERE and would not be
    # in the rollup: the output is a per-keyword MAJORITY VOTE recomputed on a
    # cadence, not a durable store with a watermark, and it is already guarded by
    # `min_articles` plus a strict-majority test. It is not acceptable for
    # `read_snapshot`, whose one snapshot is exactly what makes an export's two
    # passes agree -- see that module for why it is deliberately left alone.
    votes = _LanguageVotes()
    art_lang: ArticleLanguageMap | None = None  # only a NULL-language mention needs it
    from_mentions = from_articles = unmeasured = 0
    cursor_id = 0
    while True:
        result = session.execute(
            text(
                "SELECT id, keyword_id, article_id, language FROM keyword_mentions "
                "WHERE id > :cursor ORDER BY id LIMIT :n"
            ),
            {"cursor": cursor_id, "n": _LANG_SCAN_CHUNK},
        )
        chunk = result.fetchall()
        result.close()  # belt; the fetchall above is what completes the statement
        if not chunk:
            break
        for _mid, kid, aid, mention_lang in chunk:
            if mention_lang:
                lang = mention_lang
                from_mentions += 1
            else:
                if art_lang is None:
                    art_lang = ArticleLanguageMap(session)
                resolved = art_lang.mention_language(int(aid))
                if resolved is None:
                    unmeasured += 1
                    continue
                lang = resolved
                from_articles += 1
            votes.add(int(kid), lang)
        cursor_id = int(chunk[-1][0])
        # Savepoint-aware, per the recorded lesson that a store helper committing
        # internally breaks any caller-owned savepoint. Neither caller nests this
        # today, and the function already commits its own updates below, but a
        # flush inside a nested transaction is the safe form either way.
        if session.in_nested_transaction():
            session.flush()
        else:
            session.commit()
        if should_stop is not None and should_stop():
            return {
                "keywords_with_signature": votes.keywords,
                "relanguaged": 0,
                "null_to_lang": 0,
                "lang_to_lang": 0,
                "respelled": 0,
                "votes_from_mentions": from_mentions,
                "votes_from_articles": from_articles,
                "mentions_unmeasured": unmeasured,
                "complete": False,
            }

    # 2) decide the signature per keyword + collect the changes vs the stored language.
    # The keywords are read in keyset chunks: iterating the query itself fetched every
    # keyword before yielding the first (SQLAlchemy 2.0's ORM loading does not stream
    # without yield_per), 313 bytes each, ~930 MB at 2.98 M keywords. A correction
    # written between chunks never moves the scan, which is keyed on id.
    relanguaged = null_to_lang = lang_to_lang = respelled = 0
    updates: list[dict] = []
    for kid, stored in keyset_scan(session.query(Keyword.id, Keyword.language), Keyword.id):
        langs = votes.get(int(kid))
        if not langs:
            continue
        total = sum(langs.values())
        sig_lang, sig_n = max(langs.items(), key=lambda kv: kv[1])
        # A clear majority (> half), backed by enough distinct articles.
        if sig_n < min_articles or sig_n * 2 <= total:
            continue
        if (stored or None) == sig_lang:
            continue
        updates.append({"id": int(kid), "language": sig_lang})
        if len(updates) >= _LANG_UPDATE_BATCH:
            _write_keyword_languages(session, updates)
            updates = []
        if stored and normalize_lang(stored) == sig_lang:
            respelled += 1  # "en-US" -> "en": the same language, one spelling
            continue
        relanguaged += 1
        if stored:
            lang_to_lang += 1
        else:
            null_to_lang += 1
    if updates:
        _write_keyword_languages(session, updates)
    return {
        "keywords_with_signature": votes.keywords,
        "relanguaged": relanguaged,
        "null_to_lang": null_to_lang,
        "lang_to_lang": lang_to_lang,
        "respelled": respelled,
        "votes_from_mentions": from_mentions,
        "votes_from_articles": from_articles,
        "mentions_unmeasured": unmeasured,
        "complete": True,
    }


def reconcile_keyword_entity_status(session: Session) -> dict:
    """Downgrade a keyword's stale ``is_entity`` flag when it can no longer be a
    valid acronym under the CURRENT extraction rule (audit finding 2026-07-17).

    ``_get_or_create_keyword`` only ever UPGRADES a keyword (term -> entity, when a
    later mention is recognised as one); there was no corresponding downgrade, so a
    ``Keyword`` row created under the PRE-2026-06-16 rule (any Title-Case word) --
    or one whose ``normalized_term`` simply no longer matches the acronym shape --
    stays flagged an entity FOREVER, even across a full re-index (the same
    ``_get_or_create_keyword`` chokepoint every re-index path calls). This mirrors
    :func:`reconcile_keyword_language`: a background pass, off the request path,
    counts only, no score.

    SCOPE (deliberately conservative): only ``entity_type == "entity"`` rows -- the
    GENERIC acronym bucket ``_entities()`` assigns when a term is NOT a gazetteer
    match (see extract.py's ``kind=self.gazetteer.get(norm.casefold(), "entity")``).
    A gazetteer-matched named entity (``entity_type`` "person"/"org"/"location") is
    a DIFFERENT, still-valid signal (gazetteer membership, never governed by the
    Title-Case/acronym rule this fix targets) and is intentionally left untouched.

    HONEST LIMITATION: the acronym rule's "not adjacent to another all-caps word"
    check is CONTEXT-dependent (it needs the surrounding article text, which would
    mean re-decrypting content through the SQLCipher codec for every candidate --
    the exact perf trap this codebase avoids elsewhere). This pass only re-checks
    the SHAPE-only, context-free part of the rule (an all-caps token of length >= 2,
    not a known non-acronym/CTA/accented-Latin/multi-transition-code false
    positive) against the keyword's own stored ``normalized_term`` -- a keyword that
    fails even that shape check can NEVER be a valid acronym under ANY context, so
    downgrading it is always correct. It does NOT attempt to re-derive the
    headline-adjacency exclusion (which could, in principle, also downgrade a
    genuinely valid acronym that only failed because of its original sentence
    position) -- that half of the rule is left to a full re-index, which already
    re-runs the whole extractor over the real text.
    """
    from src.analytics.extract import (
        _ACCENTED_LATIN_RE,
        _ACRONYM_STOP,
        _CTA_STOP,
        _is_caps_run_word,
        _is_code_token,
    )

    def _fails_the_shape_check(term: str) -> bool:
        if not _is_caps_run_word(term):
            return True
        cf = term.casefold()
        if cf in _ACRONYM_STOP or cf in _CTA_STOP:
            return True
        if _ACCENTED_LATIN_RE.search(term) or _is_code_token(term):
            return True
        return False

    checked = downgraded = 0
    updates: list[dict] = []
    for kid, term in session.query(Keyword.id, Keyword.normalized_term).filter(
        Keyword.is_entity.is_(True), Keyword.entity_type == "entity"
    ):
        checked += 1
        if _fails_the_shape_check(term):
            updates.append({"id": int(kid), "is_entity": False, "entity_type": None})
            downgraded += 1
    # One hold of the gate per ``_LANG_UPDATE_BATCH`` rows (2026-10-16, write-gate holds): the first version wrote every downgrade in one
    # hold, and the first pass after the acronym rule changes is the one that downgrades the most. Each row is its own correction, so a
    # pass that stops between two batches leaves the earlier ones written and the next pass finds the rest.
    for lo in range(0, len(updates), _LANG_UPDATE_BATCH):
        _write_keyword_updates(session, updates[lo : lo + _LANG_UPDATE_BATCH])
    return {"checked": checked, "downgraded": downgraded}


def _keyword_majority_language(
    langs: dict[str, int] | None, *, min_keywords: int
) -> str | None:
    """Pick an article's DEDUCED language from the languages of its indexed keywords.

    ``langs`` maps ``language -> number of the article's language-tagged keywords in it``.
    Returns a language only on a CLEAR majority — ``> half`` of the tagged keywords agree
    AND the winning language is backed by ``>= min_keywords`` keywords — so it is
    evidence, never a guess; a tie or too-few keywords returns ``None`` (honest unknown)."""
    if not langs:
        return None
    total = sum(langs.values())
    sig_lang, sig_n = max(langs.items(), key=lambda kv: kv[1])
    if sig_n < min_keywords or sig_n * 2 <= total:
        return None
    return sig_lang


def reconcile_article_language(
    session: Session,
    *,
    limit: int = 300,
    after_id: int = 0,
    min_keywords: int = 3,
) -> dict:
    """Backfill the DEDUCED language of UNKNOWN articles (maintainer ask 2026-07-02).

    An "unknown" article has NEITHER an asserted ``language`` (source/extractor) NOR a
    ``detected_language`` (the offline detector). ``index_article`` deduces a language at
    ingest, but it is forward-only and confidence-gated, so (a) articles ingested before
    that existed and (b) articles the text detector could not resolve (too short / low
    confidence) stay unknown. This pass assigns a language to those, storing it ONLY in
    ``detected_language`` (the DEDUCED channel) — the asserted ``language`` is NEVER
    written, preserving the two-class asserted-vs-deduced model.

    TWO-TIER deduction, most-reliable first:
      1. TEXT — :func:`~src.analytics.langdetect.detect_language` over the article content
         (the confidence-gated offline detector). This is the same signal ingest uses.
      2. KEYWORDS (the maintainer's suggested fallback, only when text fails) — the
         DOMINANT language among the article's own indexed keywords' languages, gated on a
         real majority (``> half`` agree AND ``>= min_keywords`` keywords) so it is a
         measured signal, not a guess. A keyword's language is itself a deduced signal
         (reconciled by :func:`reconcile_keyword_language`), so this stays in the deduced
         channel by construction. Truly undeterminable articles are LEFT unknown (honest).

    PERF (the SQLCipher codec column-order trap, ledger): NEVER a
    ``keyword_mentions -> articles`` join to read a keyword's language (that drags whole
    ~35 KB article rows through the codec). Instead a covering ``(article_id, keyword_id)``
    mention scan restricted to the candidate batch, then the languages of just those
    keywords by id, joined in Python. The per-article CONTENT read for the text detector
    is unavoidable, so the pass is BOUNDED + RESUMABLE (``after_id`` cursor, ``done`` flag),
    exactly like :func:`reindex_all_batch` — call repeatedly with ``after_id=last_id``.

    Idempotent: the candidate filter excludes any article that already has a language of
    either class, so a re-run never re-touches a resolved article. Counts only, no score.
    """
    from sqlalchemy import or_

    from src.analytics.langdetect import SUPPORTED, detect_language

    _empty_lang = or_(Article.language.is_(None), Article.language == "")
    _empty_det = or_(Article.detected_language.is_(None), Article.detected_language == "")

    # 1) candidate UNKNOWN article ids (id > cursor), oldest first, bounded. Selects only
    # the id — no content decrypt in this scan.
    ids = [
        int(r[0])
        for r in (
            session.query(Article.id)
            .filter(Article.id > after_id, _empty_lang, _empty_det, not_a_stand_in_article_id(Article.id))
            .order_by(Article.id)
            .limit(max(1, limit))
            .all()
        )
    ]
    if not ids:
        return {
            "scanned": 0,
            "set_by_text": 0,
            "set_by_keywords": 0,
            "still_unknown": 0,
            "last_id": after_id,
            "done": True,
        }

    # 2) per-article keyword-language distribution for THIS batch only (the tier-2 signal).
    # A covering (article_id, keyword_id) mention scan for the batch, then the languages
    # of THOSE keywords only, both chunked under the SQLite variable cap -- NEVER the
    # codec-trap join through the articles table. It used to read every keyword's
    # language into a dict on every batch: ~1.3 GB of Python objects at the 2.98 M
    # keywords of the 2026-09-26 crash bundle, for a batch that mentions a few thousand.
    pairs: list[tuple[int, int]] = []
    for i in range(0, len(ids), 500):
        chunk = ids[i : i + 500]
        pairs.extend(
            (int(aid), int(kid))
            for aid, kid in session.query(
                KeywordMention.article_id, KeywordMention.keyword_id
            ).filter(KeywordMention.article_id.in_(chunk))
        )
    kids = sorted({kid for _aid, kid in pairs})
    kw_lang: dict[int, str] = {}
    for i in range(0, len(kids), 500):
        for kid, lang in session.query(Keyword.id, Keyword.language).filter(
            Keyword.id.in_(kids[i : i + 500]),
            Keyword.language.isnot(None),
            Keyword.language != "",
        ):
            if lang:  # excluded by the filter; narrows the Optional column
                kw_lang[int(kid)] = lang
    dist: dict[int, dict[str, int]] = {}
    for aid, kid in pairs:
        lang = kw_lang.get(kid)
        if lang is None or lang not in SUPPORTED:
            continue
        d = dist.setdefault(aid, {})
        d[lang] = d.get(lang, 0) + 1

    # 3) deduce per article: text first, keyword-majority fallback, else leave unknown.
    set_by_text = set_by_keywords = still_unknown = 0
    updates: list[dict] = []
    last_id = after_id
    for aid in ids:
        last_id = aid
        art = session.get(Article, aid)
        if art is None:  # deleted mid-run
            continue
        content = art.get_content() if hasattr(art, "get_content") else (art.content or "")
        deduced = detect_language(content)  # tier 1 (reliable text detector)
        if not deduced:  # tier 2 (keyword majority — the maintainer's fallback)
            deduced = _keyword_majority_language(dist.get(aid), min_keywords=min_keywords)
            if deduced:
                set_by_keywords += 1
        else:
            set_by_text += 1
        if deduced:
            updates.append({"id": aid, "detected_language": deduced})
        else:
            still_unknown += 1

    if updates:
        # Gated explicitly: see the C8 note above -- bulk_update_mappings is invisible
        # to both write-gate hooks.
        from src.database.writer import connection_first, write_lock

        connection_first(session)
        with write_lock():
            session.bulk_update_mappings(Article, updates)
            session.commit()

    remaining = (
        session.query(Article.id)
        .filter(Article.id > last_id, _empty_lang, _empty_det, not_a_stand_in_article_id(Article.id))
        .count()
    )
    return {
        "scanned": len(ids),
        "set_by_text": set_by_text,
        "set_by_keywords": set_by_keywords,
        "still_unknown": still_unknown,
        "last_id": last_id,
        "done": remaining == 0,
    }


def counter_basis_or_none(session: Session) -> dict | None:
    """:func:`counter_envelope` as a dict, for a surface that shows the counters beside other content (row 422 P6).

    Read inside a SAVEPOINT, so a failure (a store without the marker's table, a locked page) leaves the caller's
    transaction usable and answers None (no basis shown). A deadline or a memory floor is the caller's to honour and is
    raised, never swallowed."""
    from src.database.maintenance import StatementTimeout

    try:
        with session.begin_nested():
            return counter_envelope(session).to_dict()
    except StatementTimeout:
        raise
    except Exception as exc:  # noqa: BLE001 - a surface never fails on its disclosure
        log_failure(_LOG, "counter basis not read", exc, level=logging.DEBUG)
        return None


def counter_envelope(session: Session, *, window_hours: int | None = None, now=None):
    """The honesty envelope (Slice 1) over the maintained keyword counters (Slice 2).

    Cheap (``O(keywords)`` — never a mention scan): the hot endpoints call this to
    disclose their counter-backed numbers as ``exact`` vs ``estimated``. The envelope's
    ``value`` is the number of keywords whose counters back the view (``n``); its
    ``basis`` is:

      * ``exact``     — every keyword-with-mentions was reconciled within the freshness
        window (the counters are verified equal to the canonical store);
      * ``estimated`` — some keyword is unreconciled (NULL watermark) or its last
        reconcile is stale, so the counters MAY have drifted (cascade delete) and are an
        honest best-effort.

    ``as_of`` is real, never fabricated: the reconcile watermark when known, else the
    serve time for an as-yet-unverified maintained snapshot.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func

    from src.analytics.counter_deferral import deferral_open_since
    from src.analytics.envelope import Envelope, now_iso

    win = window_hours if window_hours is not None else _fresh_window_hours()
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=win)

    n = int(session.query(func.count(Keyword.id)).filter(Keyword.mention_count > 0).scalar() or 0)
    method = (
        "denormalised per-keyword counters maintained at index time; "
        "reconciled exactly against the corpus in the background"
    )
    # R22. A deferred re-index stops maintaining the counters WITHOUT touching
    # last_reconciled_at, so the watermarks below would keep answering `exact` over
    # counters that are drifting. The marker is checked FIRST and overrides them: while
    # it is open the only honest basis is `estimated`, whatever the watermarks say. That
    # includes n == 0: a fresh store's first deferred drain writes mentions and no counter,
    # and `exact 0` there claimed that nothing was counted while it was being written.
    deferred_since = deferral_open_since(session)
    if deferred_since is not None:
        return Envelope.estimated(
            n,
            as_of=deferred_since,
            method=(
                method
                + f"; MAINTENANCE DEFERRED since {deferred_since} for an exclusive "
                "re-index -- these counters have not been updated since then and are "
                "reconciled when it finishes"
            ),
            n=n,
        )
    # R101 on an upgraded store: until the start-up upkeep has recomputed the counters without quarantined
    # articles, they still count them. Its own row, never the shared deferral marker (quarantine_transition.py).
    from src.analytics.quarantine_transition import R101_PENDING_KEY
    from src.database.models import DerivedMeta

    r101_owed = session.get(DerivedMeta, R101_PENDING_KEY)
    # R856 (4): an open source delete whose stored shifts cannot be read: its segment rows' share of the counters cannot be
    # taken off at query time, so the counters may still count them until the delete finishes.
    from src.analytics.quarantine_scope import any_deleting, deleting_shifts_unreadable

    if r101_owed is None and any_deleting(session) and deleting_shifts_unreadable(session):
        return Envelope.estimated(
            n,
            as_of=now_iso(),
            method=method + "; a source deletion is pending and its segment share could not be read: these counters may "
            "still count that source's articles until the deletion finishes",
            n=n,
        )
    if r101_owed is not None:
        return Envelope.estimated(
            n,
            as_of=str(r101_owed.value or now_iso()),
            method=(
                method
                + f"; an upgrade recompute is owed since {r101_owed.value}: these counters may still count "
                "quarantined articles until the app finishes starting up"
            ),
            n=n,
        )
    if n == 0:
        # No counters back anything yet — an empty/fresh corpus. Honest, computed now.
        return Envelope.exact(0, as_of=now_iso(), method=method, n=0)

    # Is any keyword-with-mentions unreconciled or stale? Short-circuits (LIMIT 1).
    stale = (
        session.query(Keyword.id)
        .filter(Keyword.mention_count > 0)
        .filter(
            (Keyword.last_reconciled_at.is_(None)) | (Keyword.last_reconciled_at < cutoff)
        )
        .first()
    )
    # The reconcile watermark = the OLDEST verification among counter-backing keywords
    # (min ignores NULLs in SQL; we already detected NULLs via `stale`).
    watermark = (
        session.query(func.min(Keyword.last_reconciled_at))
        .filter(Keyword.mention_count > 0)
        .scalar()
    )
    if stale is not None:
        # Estimated: as_of = the last KNOWN-exact reconcile time if one exists ("exact
        # as of then, may have drifted since"), else the serve time (never reconciled).
        as_of = watermark.isoformat(timespec="seconds") if watermark else now_iso()
        return Envelope.estimated(n, as_of=as_of, method=method, n=n)
    return Envelope.exact(n, as_of=watermark.isoformat(timespec="seconds"), method=method, n=n)


def maybe_reconcile_counters(session: Session) -> dict:
    """Run :func:`reconcile_keyword_counters` only when the counters are NOT fresh.

    The bounded background trigger (called where ``warm_cache`` runs, after a scrape
    pass — OFF the request path). When the envelope already reports ``exact`` this is a
    cheap no-op, so it naturally throttles to roughly once per freshness window. Returns
    the reconcile tally, or ``{"skipped": "fresh"}`` when nothing needed repair.
    """
    if counter_envelope(session).is_exact():
        return {"skipped": "fresh"}
    try:
        return reconcile_keyword_counters(session)
    except Exception as exc:  # noqa: BLE001 - a background safety net must never break the pass
        session.rollback()
        log_failure(_LOG, "background keyword-counter reconcile failed", exc, level=logging.WARNING)
        return {"skipped": "error"}


def _cleanup_marker_path():
    from src.paths import data_dir

    return data_dir() / "keyword_cleanup.json"


def keyword_cleanup_state() -> dict:
    """The last automatic keyword-cleanup run (for the diagnostics logs). Never raises."""
    import json

    try:
        p = _cleanup_marker_path()
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a diagnostic read must never crash
        pass
    return {"last_run": None}


def _cleanup_hours() -> float:
    """Minimum hours between automatic keyword-cleanup passes (OO_KEYWORD_CLEANUP_HOURS)."""
    import os

    try:
        return float(os.environ.get("OO_KEYWORD_CLEANUP_HOURS", "12"))
    except ValueError:
        return 12.0


def _skip_error(exc: BaseException) -> dict:
    """C8: a step's ``{"skipped": ...}`` record on its degrade-never-crash path.

    Was a bare ``{"skipped": "error"}`` for every exception — a string that says
    something failed and nothing about what, so the diagnostics bundle showed the
    same undiagnosable value on every run. Names the exception class + message
    (``pass_journal.phase.__exit__``'s ``f"{type(e).__name__}: {e}"`` convention, so the
    bundle has one exception-string shape, not two), truncated like every other
    exception string this module records into a report dict."""
    # The engine's words can carry the statement it failed on, and this record reaches the
    # diagnostics bundle: the passphrase is taken out of the whole text before it is cut.
    return {"skipped": engine_text(exc, 200, typed=True)}


def maybe_cleanup_keywords(session: Session, *, now=None) -> dict:
    """AUTOMATIC keyword cleanup (maintainer 2026-07-02: "I should not have to click
    Clean up keywords — make it automatic").

    Runs the CHEAP maintenance the button's heavy re-index doesn't require: prune the
    orphan keywords a re-index/prune leaves behind (the 69k-orphan field finding) and
    reconcile the first-write-wins keyword language. A FULL re-index (recompute every
    article's keywords/dates/sentiment) stays a MANUAL / post-upgrade action — it is far
    too heavy to run unprompted on a large corpus.

    Freshness-gated to at most once per OO_KEYWORD_CLEANUP_HOURS (default 12h) via a
    small data-dir marker, so it is a no-op on most scrape passes. Off the request path
    (called from warm_cache after a pass), best-effort, never raises. The marker records
    the last run + tally so the corpus-integrity diagnostic can show it ("automatic and
    part of the logs").

    P1.12: the prune runs under its soft deadline and may report ``complete: false``.
    While the LAST prune sweep is incomplete, the freshness gate lets the NEXT call
    RESUME the prune (only the prune — the language reconcile already ran this cycle and
    is not re-paid per resume), so a budget-bounded sweep converges pass by pass instead
    of stalling 12 h at its cursor."""
    import json
    from datetime import datetime, timedelta

    now = now or datetime.now()
    state = keyword_cleanup_state()
    last = state.get("last_run")
    fresh = False
    if last:
        try:
            fresh = datetime.fromisoformat(last) > now - timedelta(hours=_cleanup_hours())
        except (ValueError, TypeError):
            fresh = False  # unparseable marker → treat as due
    prev_prune = (state.get("last_tally") or {}).get("prune") or {}
    if fresh and prev_prune.get("complete") is not False:
        return {"skipped": "fresh", "last_run": last}

    tally: dict = {"at": now.isoformat(timespec="seconds")}
    if fresh:
        # Resume ONLY the incomplete prune sweep (bounded by its own budget); anchor the
        # 12 h cadence to the ORIGINAL run so resumes never slide the clock.
        marker_run = last
        tally["resumed_prune"] = True
        try:
            tally["prune"] = prune_orphan_keywords(session)
        except Exception as exc:  # noqa: BLE001 - a background safety net must never break the pass
            session.rollback()
            tally["prune"] = _skip_error(exc)
            _LOG.warning("automatic orphan-keyword prune resume failed: %s", tally["prune"]["skipped"])
        tally["language"] = {"skipped": "ran this cycle"}
        tally["entity_status"] = {"skipped": "ran this cycle"}
    else:
        marker_run = tally["at"]
        try:
            tally["prune"] = prune_orphan_keywords(session)
        except Exception as exc:  # noqa: BLE001 - a background safety net must never break the pass
            session.rollback()
            tally["prune"] = _skip_error(exc)
            _LOG.warning("automatic orphan-keyword prune failed: %s", tally["prune"]["skipped"])
        try:
            tally["language"] = reconcile_keyword_language(session)
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            tally["language"] = _skip_error(exc)
            _LOG.warning("automatic keyword-language reconcile failed: %s", tally["language"]["skipped"])
        try:
            tally["entity_status"] = reconcile_keyword_entity_status(session)
        except Exception as exc:  # noqa: BLE001 - a background safety net must never break the pass
            session.rollback()
            tally["entity_status"] = _skip_error(exc)
            _LOG.warning("automatic keyword-entity-status reconcile failed: %s", tally["entity_status"]["skipped"])

    # Record the marker (freshness + the diagnostics log). Best-effort.
    try:
        p = _cleanup_marker_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"last_run": marker_run, "last_tally": tally}, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:  # noqa: BLE001 - the marker is an optimisation, not correctness
        pass
    _LOG.info("automatic keyword cleanup: %s", tally)
    return tally
