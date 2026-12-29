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


def tally(by_article: Iterable[tuple[int, str | None]]) -> dict[str, int]:
    """``{"articles", "read_before", "no_link"}`` from (article id, the word on one of its links) pairs: an article counts
    once, as read the present way when any of its pairs says so. For a figure whose articles all have a link."""
    now: dict[int, bool] = {}
    for aid, word in by_article:
        now[int(aid)] = now.get(int(aid), False) or word in READ_NOW
    return {"articles": len(now), "read_before": sum(1 for v in now.values() if not v), "no_link": 0}


def _last_word(ids: list[int]) -> Any:
    """(article id, the word on its newest link, that link's id) for every article of ``ids``: one row read per article."""
    from sqlalchemy import select

    from src.database.models import Article, ArticleLink

    newest = (
        select(ArticleLink.id).where(ArticleLink.article_id == Article.id).order_by(ArticleLink.id.desc()).limit(1)
        .correlate(Article).scalar_subquery()
    )
    return (
        select(Article.id, ArticleLink.classification, ArticleLink.id)
        .outerjoin(ArticleLink, ArticleLink.id == newest)
        .where(Article.id.in_(ids))
    )


def words_of(conn: Any, ids: Iterable[int]) -> dict[int, tuple[bool, bool]]:
    """``{article id: (has a link, read the present way)}``. ``conn`` is a session or a connection.

    The NEWEST link speaks for the article: when a backup adds the links an article lacked, they are the newest."""
    todo = sorted({int(i) for i in ids})
    out: dict[int, tuple[bool, bool]] = {}
    for i in range(0, len(todo), _CHUNK):
        for aid, word, link in conn.execute(_last_word(todo[i : i + _CHUNK])).all():
            out[int(aid)] = (link is not None, word in READ_NOW)
    return out


def of_articles(session: Any, ids: Iterable[int], *, files: Any = None) -> dict[str, int]:
    """``{"articles", "read_before", "no_link"}`` for a set of articles: how many were read the old way, and how many have
    no link recorded, of which nobody can say which way they were read. ``files``: the corpus files, when an article may
    live in a segment (its links are there)."""
    ids = sorted({int(i) for i in ids})
    if files is not None and files.spans_segments(ids):
        from src.analytics.corpus_files import per_file

        words: dict[int, tuple[bool, bool]] = {}
        for part in per_file(session, files, ids, lambda conn, part_ids, _seg: words_of(conn, part_ids)):
            words.update(part)
    else:
        words = words_of(session, ids)
    return {
        "articles": len(ids),
        "read_before": sum(1 for has, now in words.values() if has and not now),
        "no_link": sum(1 for has, _now in words.values() if not has),
    }


def note(reading: dict[str, int] | None) -> str:
    """The same thing in English, for a file or a tool's reader. Empty when every article was read the present way."""
    if not reading or not reading["read_before"]:
        return ""
    return (
        f"{reading['read_before']} of these {reading['articles']} articles were stored before the app read every link of a "
        f"page; {reading['no_link']} have no link recorded. " + MISSED
    )


#: Shown (x12) wherever a figure counts links of articles read the old way.
MISSED = (
    "For articles stored before the app read every link of a page, often more than half of the links are missing, more on "
    "some sites than on others. Do not compare sites by these counts."
)
