"""Which way an article's links were read, and what a figure built on links may say about it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

ROW 1696 (R1265). Until 0.7.2 the app looked for each link's HTML, written again by the parser, in the page's own text. Any
difference (attribute order, a quote, an entity) made it miss the link: on 181 saved pages 65 % of the outbound links were
missed, more on some sites than on others. Pages are not kept, so articles stored before cannot be read again.

THE MARK. ``article_links.classification`` had held the one word "other" since the classifier was archived, and nothing read
it. New rows say how the link was found:

* :data:`READ_BY_BOTH`: the old way finds this link too;
* :data:`READ_ONLY_NOW`: only the present way finds it;
* anything else ("other", NULL): the article was read the old way. An older backup brings exactly that.

It is a stored word in an existing column that backup, restore, export and wipe already carry: no schema change, no rebuild,
nothing to do when the app is updated.

TWO USES. A figure with a fixed limit ("at least 2 cited sources", a link-density threshold) counts :func:`as_before`, so an
old and a new article are measured alike. A figure that shows who cites what uses every link and says, with
:func:`of_articles` or :func:`tally`, how many of its articles were read the old way.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

READ_BY_BOTH = "read2"
READ_ONLY_NOW = "read2-added"
READ_NOW = (READ_BY_BOTH, READ_ONLY_NOW)

# Bind parameters per IN list: well under SQLite's limit.
_CHUNK = 500


def as_before() -> Any:
    """The condition that keeps the links the old way finds, in old and new articles alike (a NULL is an old row)."""
    from src.database.models import ArticleLink

    return ArticleLink.classification.is_distinct_from(READ_ONLY_NOW)


def tally(by_article: Iterable[tuple[int, str | None]]) -> dict[str, Any]:
    """:func:`of_articles`' answer from (article id, the word on one of its links) pairs: an article counts once, as read the
    present way when any of its pairs says so. For a figure whose articles all have a link."""
    now: dict[int, bool] = {}
    for aid, word in by_article:
        now[int(aid)] = now.get(int(aid), False) or word in READ_NOW
    before = sum(1 for v in now.values() if not v)
    return {"articles": len(now), "read_before": before, "no_link": 0, "say": before > 0}


def _words(ids: list[int]) -> Any:
    """(article id, its last link's id, the word on its first link, the word on its last): two rows read per article."""
    from sqlalchemy import select
    from sqlalchemy.orm import aliased

    from src.database.models import Article, ArticleLink

    first, last = aliased(ArticleLink), aliased(ArticleLink)

    def end(order: Any) -> Any:
        return (select(ArticleLink.id).where(ArticleLink.article_id == Article.id).order_by(order).limit(1)
                .correlate(Article).scalar_subquery())

    return (
        select(Article.id, last.id, first.classification, last.classification)
        .select_from(Article)
        .outerjoin(first, first.id == end(ArticleLink.id))
        .outerjoin(last, last.id == end(ArticleLink.id.desc()))
        .where(Article.id.in_(ids))
    )


def words_of(conn: Any, ids: Iterable[int]) -> dict[int, tuple[bool, bool]]:
    """``{article id: (has a link, read the present way)}``. ``conn`` is a session or a connection.

    An article's links are stored together, so its first one speaks for them all; the last one is asked too, for an article
    whose links came from two copies, one read each way. STATED LIMIT: with links from three copies, only the middle one read
    the present way, it counts as read the old way."""
    todo = sorted({int(i) for i in ids})
    out: dict[int, tuple[bool, bool]] = {}
    for i in range(0, len(todo), _CHUNK):
        for aid, link, first, last in conn.execute(_words(todo[i : i + _CHUNK])).all():
            out[int(aid)] = (link is not None, first in READ_NOW or last in READ_NOW)
    return out


def holds_older(session: Any) -> bool:
    """Is any link of the library from an article read the old way? One index seek per case, each asked alone: asked together,
    SQLite may read the whole index once it has statistics (0.1 s on two million links)."""
    from sqlalchemy import select

    from src.database.models import ArticleLink

    word = ArticleLink.classification
    # Every word but the present two, as ranges, so that the index on the column answers.
    cases = (word.is_(None), word < READ_BY_BOTH, word > READ_ONLY_NOW)
    return any(session.execute(select(ArticleLink.id).where(older).limit(1)).first() is not None for older in cases)


def of_articles(session: Any, ids: Iterable[int], *, files: Any = None) -> dict[str, Any]:
    """``{"articles", "read_before", "no_link", "say"}`` for a set of articles: how many were read the old way, and how many
    have no link recorded, of which nobody can say which way they were read. ``say``: is there anything to tell the reader
    (an article read the old way, or one without a link in a library that holds such articles).

    ``files``: the corpus files, when an article may live in a segment (its links are there). An article whose file cannot be
    read now is in none of the counts, and ``files`` is left as it was: the figure beside this one was read in full."""
    ids = sorted({int(i) for i in ids})
    parts = files is not None and files.spans_segments(ids)
    if parts:
        from dataclasses import replace

        from src.analytics.corpus_files import per_file

        mine = replace(files, missed=set(files.missed))
        words: dict[int, tuple[bool, bool]] = {}
        for part in per_file(session, mine, ids, lambda conn, part_ids, _seg: words_of(conn, part_ids)):
            words.update(part)
    else:
        words = words_of(session, ids)
    before = sum(1 for has, now in words.values() if has and not now)
    none = sum(1 for has, _now in words.values() if not has)
    say = before > 0 or (none > 0 and (parts or holds_older(session)))
    return {"articles": len(words), "read_before": before, "no_link": none, "say": say}


def note(reading: dict[str, Any] | None) -> str:
    """The same thing in English, for a file or a tool's reader. Empty when there is nothing to say."""
    if not reading or not reading["say"]:
        return ""
    return (
        f"Stored before the app read every link of a page: {reading['read_before']} of these {reading['articles']} articles. "
        f"With no link recorded: {reading['no_link']}. " + MISSED
    )


#: Shown (x12) wherever a figure counts links of articles read the old way.
MISSED = (
    "For articles stored before the app read every link of a page, often more than half of the links are missing, more on "
    "some sites than on others. Do not compare sites by these counts."
)
