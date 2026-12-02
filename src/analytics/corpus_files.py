"""The analysis aggregates over every corpus file (R826 stage 4f part 3, row 409).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

With segment files, an analysis corpus (at most ``_SQLITE_SAFE_IN_CAP`` ids) can hold articles from the shared file and
from any segment. Each article lives in exactly ONE file: an id a segment holds is the segment's, even when the shared
file has a row at the same id (the rule every browse follows), except that a query corpus follows the list it came from
(a text search lists a shared-file row at a segment's id when that row alone matched, and the figures count that row).
So each aggregate runs once per file over that file's ids only, and the partial results add up exactly: a sum adds across disjoint sets, and so does a count of DISTINCT
articles, because no article is in two of them. Rows of the shared tables (``keywords``, ``sources``) are read from the
shared file after the merge, by id.

A segment that cannot be read is never guessed: it is named in :attr:`CorpusFiles.missed`, its articles are in no figure,
and the payload says the figure is a lower bound (``total_flags``). A deadline or memory stop on a segment raises the
session's own typed error, as the same statement on the shared file would.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any


@dataclass
class CorpusFiles:
    """Which file each id of one analysis corpus lives in: ``where`` maps a segment's ids to its number (an id absent from
    it is the shared file's), ``missed`` the segments some read of this corpus could not reach."""

    seg_set: Any
    where: dict[int, int] = field(default_factory=dict)
    missed: set[int] = field(default_factory=set)
    # the stand-ins (salvage place-holders) among the located segment ids, read in their own file (``locate(stand_ins=True)``)
    stand_ins: set[int] = field(default_factory=set)

    def groups(self, ids: Iterable[int]) -> dict[int | None, list[int]]:
        """``{file: ids}`` in the order given; ``None`` is the shared file."""
        out: dict[int | None, list[int]] = {}
        for i in ids:
            out.setdefault(self.where.get(int(i)), []).append(int(i))
        return out

    def spans_segments(self, ids: Iterable[int]) -> bool:
        """Does any of ``ids`` live in a segment? (False: the shared file's own single-file path answers exactly.)"""
        return any(int(i) in self.where for i in ids)

    def readable(self, ids: Iterable[int]) -> list[int]:
        """``ids`` without those of a segment that could not be read, in order."""
        return [int(i) for i in ids if self.where.get(int(i)) not in self.missed]


def locate(seg_set: Any, ids: Iterable[int], *, watch: Any = None, chunk: int = 900, stand_ins: bool = False) -> CorpusFiles:
    """The file of each id: an id inside a segment's range is that segment's when the segment holds it, else the shared
    file's. A segment that cannot be read keeps every id of its range (their file is not known) and is ``missed``.
    ``stand_ins``: also name the stand-ins among a segment's ids, read in that segment (``CorpusFiles.stand_ins``)."""
    from src.database.segment_search import _go_on, bound, fan_out, segment_of
    from src.database.stand_in import _stand_in_article_id_select

    by_seg: dict[int, list[int]] = {}
    for i in ids:
        s = segment_of(seg_set, int(i))
        if s is not None:
            by_seg.setdefault(s, []).append(int(i))
    files = CorpusFiles(seg_set)
    if not by_seg:
        return files

    def run(seg_no: int, con: Any) -> tuple[list[int], set[int]]:
        want = by_seg[seg_no]
        held: list[int] = []
        for j in range(0, len(want), chunk):
            _go_on(seg_set, con)
            part = want[j : j + chunk]
            marks = ", ".join("?" for _ in part)
            held.extend(int(r[0]) for r in con.execute(f"SELECT id FROM articles WHERE id IN ({marks})", part))  # nosec B608 # only "?" marks are joined
        lost: set[int] = set()
        if stand_ins and held:
            with bound(seg_set, con) as c:
                _go_on(seg_set, con)
                lost = {int(r[0]) for r in c.execute(_stand_in_article_id_select())} & set(held)
        return held, lost

    got, missed = fan_out(seg_set, run, segs=list(by_seg), watch=watch)
    for seg_no, (held, lost) in got.items():
        files.stand_ins.update(lost)
        for i in held:
            files.where[i] = seg_no
    for seg_no in missed:
        for i in by_seg[seg_no]:
            files.where[i] = seg_no
    files.missed.update(missed)
    if watch is not None:
        watch.raise_if_stopped()
    return files


def per_file(session: Any, files: CorpusFiles, ids: Iterable[int], fn: Callable[[Any, list[int], int | None], Any]) -> list:
    """``fn(conn, file_ids, seg_no)`` for the shared file's ids on the session's own connection (``seg_no`` None) and for
    each readable segment's on that segment's connection, bound by the session's deadline and memory stop. Returns the
    partial results; a segment that fails is added to ``files.missed`` and gives none."""
    from src.database.maintenance import other_connection_watch
    from src.database.segment_search import _go_on, bound, fan_out

    groups = files.groups(ids)
    parts: list = []
    main_ids = groups.pop(None, [])
    if main_ids:
        parts.append(fn(session.connection(), main_ids, None))
    live = {s: v for s, v in groups.items() if s is not None and s not in files.missed}
    if not live:
        return parts
    watch = other_connection_watch(session)

    def run(seg_no: int, con: Any) -> Any:
        with bound(files.seg_set, con) as c:
            _go_on(files.seg_set, con)
            return fn(c, live[seg_no], seg_no)

    got, missed = fan_out(files.seg_set, run, segs=list(live), watch=watch)
    files.missed.update(missed)
    if watch is not None:
        watch.raise_if_stopped()
    parts.extend(got[s] for s in sorted(got, reverse=True))
    return parts


def _sum_groups(parts: list[list[tuple]], width: int) -> dict[tuple, list]:
    """Rows ``(*key, a, b, ...)`` from every file added up by key: the last ``width`` columns are summed."""
    out: dict[tuple, list] = {}
    for rows in parts:
        for r in rows:
            key = tuple(r[: len(r) - width])
            vals = [int(v or 0) for v in r[len(r) - width :]]
            cur = out.get(key)
            if cur is None:
                out[key] = vals
            else:
                for k, v in enumerate(vals):
                    cur[k] += v
    return out


# --------------------------------------------------------------------------------------------------------------------
# The aggregates. Each matches its single-file twin in ``src.analytics.queries`` field for field; ties in a ranking break
# by the group's own key, which the single statement left to the sorter.


def keyword_totals(session: Any, files: CorpusFiles, ids: list[int], slice_size: int) -> dict[int, list[int]]:
    """``{keyword_id: [mentions, articles]}`` over every file (every kind: the caller filters by kind on the shared file)."""
    from sqlalchemy import func, select

    from src.database.derived_views import KeywordMentionRead
    from src.database.models import KeywordMention

    def fn(conn: Any, part_ids: list[int], seg_no: int | None) -> list[tuple]:
        km = KeywordMentionRead if seg_no is None else KeywordMention  # a segment has the table, not the view over it
        rows: list[tuple] = []
        ordered = sorted(set(part_ids))
        for j in range(0, len(ordered), slice_size):
            q = (
                select(km.keyword_id, func.sum(km.count), func.count(func.distinct(km.article_id)))
                .where(km.article_id.in_(ordered[j : j + slice_size]))
                .group_by(km.keyword_id)
            )
            rows.extend(tuple(r) for r in conn.execute(q).fetchall())
        return rows

    summed = _sum_groups(per_file(session, files, ids, fn), 2)
    return {int(k[0]): v for k, v in summed.items()}


def kind_keyword_ids(session: Any, keyword_ids: list[int], kind: str | None, apply_kind: Callable) -> set[int]:
    """The ids among ``keyword_ids`` whose shared-file ``keywords`` row is of ``kind`` (every id that has a row, no kind)."""
    from src.database.models import Keyword

    out: set[int] = set()
    for j in range(0, len(keyword_ids), 500):
        q = session.query(Keyword.id).filter(Keyword.id.in_(keyword_ids[j : j + 500]))
        out.update(int(k) for (k,) in apply_kind(q, kind).all())
    return out


def facet_groups(session: Any, files: CorpusFiles, ids: list[int], facet: str) -> dict[tuple, list]:
    """``who`` / ``where`` / ``when`` groups over every file: ``{key: [articles, mentions]}`` (``where`` adds lat, lon)."""
    from sqlalchemy import func, select

    from src.database.models import ArticleEntity, ArticleMentionedDate, ArticleMentionedPlace

    stmt: Callable[[list[int]], Any]
    if facet == "who":
        e = ArticleEntity
        stmt = lambda part: (  # noqa: E731
            select(e.name, e.entity_class, func.count(func.distinct(e.article_id)), func.sum(e.mentions))
            .where(e.article_id.in_(part)).group_by(e.name, e.entity_class)
        )
    elif facet == "where":
        p = ArticleMentionedPlace
        stmt = lambda part: (  # noqa: E731
            select(p.name, p.country, p.kind, func.count(func.distinct(p.article_id)), func.sum(p.mentions),
                   func.max(p.lat), func.max(p.lon))
            .where(p.article_id.in_(part)).group_by(p.name, p.country, p.kind)
        )
    else:
        d = ArticleMentionedDate
        yr = func.strftime("%Y", d.mentioned_on)
        stmt = lambda part: (  # noqa: E731
            select(yr, func.count(func.distinct(d.article_id)), func.count(d.id))
            .where(d.article_id.in_(part), d.status != "rejected", yr.isnot(None), yr != "").group_by(yr)
        )

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[tuple]:
        return [tuple(r) for r in conn.execute(stmt(part_ids)).fetchall()]

    out: dict[tuple, list] = {}
    for rows in per_file(session, files, ids, fn):
        for r in rows:
            if facet == "where":
                key, a, m, lat, lon = tuple(r[:3]), r[3], r[4], r[5], r[6]
            else:
                key, a, m, lat, lon = tuple(r[:-2]), r[-2], r[-1], None, None
            cur = out.get(key)
            if cur is None:
                out[key] = [int(a or 0), int(m or 0), lat, lon]
            else:
                cur[0] += int(a or 0)
                cur[1] += int(m or 0)
                # MAX over the union is the max of the per-file maxima, NULL only where every file had NULL
                cur[2] = lat if cur[2] is None else (cur[2] if lat is None else max(cur[2], lat))
                cur[3] = lon if cur[3] is None else (cur[3] if lon is None else max(cur[3], lon))
    return out


def facet_article_ids(session: Any, files: CorpusFiles, ids: list[int], facet: str, value: str) -> set[int]:
    """The ids of the corpus carrying one facet value, read in each article's own file."""
    from sqlalchemy import func, select

    from src.database.models import (
        Article,
        ArticleEntity,
        ArticleMentionedDate,
        ArticleMentionedPlace,
    )

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[int]:
        if facet == "entity":
            q = select(ArticleEntity.article_id).where(ArticleEntity.article_id.in_(part_ids), ArticleEntity.name == value)
        elif facet == "place":
            q = select(ArticleMentionedPlace.article_id).where(
                ArticleMentionedPlace.article_id.in_(part_ids), ArticleMentionedPlace.name == value)
        elif facet == "when":
            yr = func.strftime("%Y", ArticleMentionedDate.mentioned_on)
            q = select(ArticleMentionedDate.article_id).where(
                ArticleMentionedDate.article_id.in_(part_ids), ArticleMentionedDate.status != "rejected", yr == str(value))
        elif facet == "source":
            q = select(Article.id).where(Article.id.in_(part_ids), Article.source_id == int(value))
        else:
            q = select(Article.id).where(Article.id.in_(part_ids), Article.language == value)
        return [int(r[0]) for r in conn.execute(q.distinct()).fetchall()]

    return {i for rows in per_file(session, files, ids, fn) for i in rows}


def source_language_counts(session: Any, files: CorpusFiles, ids: list[int]) -> tuple[dict[Any, int], dict[Any, int]]:
    """``({source_id: n}, {language: n})`` over every file."""
    from sqlalchemy import func, select

    from src.database.models import Article

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> tuple[list, list]:
        src = conn.execute(select(Article.source_id, func.count(Article.id))
                           .where(Article.id.in_(part_ids)).group_by(Article.source_id)).fetchall()
        lang = conn.execute(select(Article.language, func.count(Article.id))
                            .where(Article.id.in_(part_ids), Article.language.isnot(None))
                            .group_by(Article.language)).fetchall()
        return [tuple(r) for r in src], [tuple(r) for r in lang]

    parts = per_file(session, files, ids, fn)
    srcs = {k[0]: v[0] for k, v in _sum_groups([p[0] for p in parts], 1).items()}
    langs = {k[0]: v[0] for k, v in _sum_groups([p[1] for p in parts], 1).items()}
    return srcs, langs


def sentiment_rows(session: Any, files: CorpusFiles, ids: list[int]) -> list[tuple]:
    """``(label, score, language)`` of every article of the corpus, each from its own file."""
    from sqlalchemy import select

    from src.database.models import Article

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[tuple]:
        q = select(Article.sentiment_label, Article.sentiment_score, Article.language).where(Article.id.in_(part_ids))
        return [tuple(r) for r in conn.execute(q).fetchall()]

    return [r for rows in per_file(session, files, ids, fn) for r in rows]


def source_spans(session: Any, files: CorpusFiles, ids: list[int]) -> dict[int, list]:
    """``{source_id: [articles, tone_sum, tone_n, first, last]}`` over every file (articles with no source left out)."""
    from sqlalchemy import func, select

    from src.database.models import Article

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[tuple]:
        q = (
            select(Article.source_id, func.count(Article.id), func.sum(Article.sentiment_score),
                   func.count(Article.sentiment_score), func.min(Article.published_at), func.max(Article.published_at))
            .where(Article.id.in_(part_ids), Article.source_id.isnot(None))
            .group_by(Article.source_id)
        )
        return [tuple(r) for r in conn.execute(q).fetchall()]

    out: dict[int, list] = {}
    for rows in per_file(session, files, ids, fn):
        for sid, n, tsum, tn, first, last in rows:
            cur = out.get(int(sid))
            if cur is None:
                out[int(sid)] = [int(n or 0), float(tsum) if tsum is not None else None, int(tn or 0), first, last]
                continue
            cur[0] += int(n or 0)
            if tsum is not None:
                cur[1] = float(tsum) + (cur[1] or 0.0)
            cur[2] += int(tn or 0)
            if first is not None and (cur[3] is None or first < cur[3]):
                cur[3] = first
            if last is not None and (cur[4] is None or last > cur[4]):
                cur[4] = last
    return out


# --------------------------------------------------------------------------------------------------------------------
# Part 3b: the rows the coordination clusters and the Links tab need from each article's own file.


def article_texts(session: Any, files: CorpusFiles, ids: list[int]) -> list[dict]:
    """Each readable article's ``id``, ``title``, ``text`` (the stored content, decompressed as ``Article.get_content``
    does), ``source_id``, ``url`` and ``published_at``, read in its own file (an article of a segment that cannot be read
    is in none)."""
    from sqlalchemy import select

    from src.database.models import Article

    t = Article.__table__

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[dict]:
        q = select(t.c.id, t.c.title, t.c.content, t.c.compressed_content, t.c.source_id, t.c.url,
                   t.c.published_at).where(t.c.id.in_(part_ids))
        return [dict(r._mapping) for r in conn.execute(q).fetchall()]

    out: list[dict] = []
    for rows in per_file(session, files, ids, fn):
        for r in rows:
            packed = r.pop("compressed_content", None)
            if packed:
                from src.utils.compression import database_compressor

                r["text"] = database_compressor.decompress_text_from_storage(packed)
            else:
                r["text"] = r.get("content") or ""
            r.pop("content", None)
            out.append(r)
    return out


def article_source_ids(session: Any, files: CorpusFiles, ids: list[int]) -> dict[int, int | None]:
    """``{article_id: source_id}`` for every readable article, read in its own file."""
    from sqlalchemy import select

    from src.database.models import Article

    def fn(conn: Any, part_ids: list[int], _seg: int | None) -> list[tuple]:
        return [tuple(r) for r in conn.execute(select(Article.id, Article.source_id).where(Article.id.in_(part_ids)))]

    return {int(a): (int(s) if s is not None else None) for rows in per_file(session, files, ids, fn) for a, s in rows}


# --- row 409 (R826 condition (1) follow-up): a read made while the segment set is closed ------------------------------


def segments_closed_with_files() -> bool:
    """True when segment files exist (or are known to) but no set is open here, so a read of the corpus now reaches the
    shared file alone and its figures are a lower bound. The rule: no set is open (``segment_search.active()`` is None),
    ``segment_open.segments_closed()``, AND either the last registry read found segments, or the registry could not be read
    and a segment file is present in the corpus folder. A store with no segment at all stays exact, as before.

    The folder check runs only in that last case (registry unread): one directory listing, never memoised, since the
    files it looks for are the ones a restore or an erase changes. A folder that cannot be listed counts as present."""
    from src.database import segment_open as _segopen
    from src.database import segment_search as _segsearch

    if _segsearch.active() is not None or not _segopen.segments_closed():
        return False
    if _segopen._LAST_HAD_SEGMENTS:
        return True
    return bool(_segopen._REGISTRY_UNREAD) and _segment_file_present(_segopen.corpus_folder())


def _segment_file_present(folder: Any) -> bool:
    """Is a ``seg-<n>.db`` file in ``folder``? (The name rule is ``segments.SEGMENT_NAME_RE``.)"""
    import os

    from src.database.segments import SEGMENT_NAME_RE

    try:
        with os.scandir(folder) as it:
            return any(SEGMENT_NAME_RE.match(e.name) for e in it)
    except FileNotFoundError:
        return False  # no corpus folder: no segment file was ever made here
    except OSError:
        return True  # a folder that cannot be listed: segments may be there, so never "exact"


def snapshot() -> tuple[int, bool]:
    """What to read BEFORE a read that may find no segment set open: the segment view (``segment_open.view``), then
    whether a set is open. See :func:`read_missed_segments`."""
    from src.database import segment_open as _segopen
    from src.database import segment_search as _segsearch

    v = _segopen.view()
    return v, _segsearch.active() is not None


def read_missed_segments(before: tuple[int, bool]) -> bool:
    """After a read that used no segment set (``before`` is :func:`snapshot` taken just before it): did segment files exist
    that it left out? True when:

    * the set is closed with files now (:func:`segments_closed_with_files`); or
    * a set is open now and none was open before the read (it opened while the read ran); or
    * a set is open now and the view moved since ``before`` (it closed and opened again while the read ran).

    A set open before and now with an unchanged view means the read could have used it; the caller's own coverage then says
    what it read. Not covered: a close AND a whole reopen (a registry read) both done while neither has moved the view yet."""
    from src.database import segment_open as _segopen
    from src.database import segment_search as _segsearch

    if segments_closed_with_files():
        return True
    if _segsearch.active() is None:
        return False
    view_before, open_before = before
    return not open_before or _segopen.view() != view_before
