"""Row 504: the text search's resolve gives the same rows and the same order whichever form answers it.

The INDEX form (one scan of the sort column's index, ``INDEXED BY``) and the ROW form (one statement over
``json_each``, a table row read per match) are chosen by the number of matches for the size of the store;
these tests force each, on mixed values (NULL, "", case and accent variants, ties) and on quarantined,
never-judged and stand-in rows, and compare every sort in both directions. A store missing the index
must take the row form and still answer. ``src.api.main`` needs the crypto extra, so these run in CI.
"""

from __future__ import annotations

import random
from datetime import datetime

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

try:
    from src.api.main import _query_articles  # noqa: E402

    _HAVE_MAIN = True
except BaseException:  # noqa: BLE001  # pragma: no cover - crypto extra/native ext absent in the bare sandbox
    _HAVE_MAIN = False

from src.database.models import Article, Base, Source  # noqa: E402
from tests._app_engine import app_sqlite_engine

pytestmark = pytest.mark.skipif(not _HAVE_MAIN, reason="src.api.main needs the crypto extra (runs in CI)")

_NAMES = [None, "", "apple", "Apple", "APPLE", "Élan", "élan", "Zeta", "zeta", "ß", "SS", "日本", "Ωmega", "Ä", "a"]
_SORTS = ("relevance", "keyword_count", "title", "source", "language", "date", "words", "sentiment", "top_keyword")


@pytest.fixture()
def store():
    from src.database.fts import ensure_fts
    from src.database.maintenance import ensure_hot_indexes
    from src.database.stand_in import ARTICLE_REASON

    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_hot_indexes(engine)
    s = sessionmaker(bind=engine, future=True)()
    srcs = [Source(name=n, domain=f"d{i}.test") for i, n in enumerate(n for n in _NAMES if n)]
    s.add_all(srcs)
    s.commit()
    rng = random.Random(504)
    langs = [None, "", "en", "EN", "fr", "zh"]
    for i in range(240):
        flag = rng.choice([False, False, False, True])
        s.add(Article(
            url=f"https://r.test/{i}", canonical_url=f"https://r.test/{i}", source_id=srcs[rng.randrange(len(srcs))].id,
            title=_NAMES[rng.randrange(len(_NAMES))],
            content=("shared news content " if rng.random() < 0.8 else "other words ") * rng.randint(1, 4),
            hash=f"{i:064d}", language=langs[rng.randrange(len(langs))],
            word_count=rng.choice([None, 0, 5, 5, 100]), sentiment_score=rng.choice([None, -0.5, 0.0, 0.0, 0.7]),
            top_keyword_count=rng.choice([None, 0, 1, 1, 3]),
            published_at=rng.choice([None, datetime(2024, 1, 1), datetime(2024, 1, 1), datetime(2025, 6, 1, 12, 30)]),
            quarantined=flag,
            quarantine_reason=ARTICLE_REASON if (flag and rng.random() < 0.3) else None,
        ))
    s.commit()
    # never judged: written as NULL afterwards, since the column default fills an unset flag with False
    s.execute(text("UPDATE articles SET quarantined = NULL WHERE id % 5 = 0 AND quarantined = 0"))
    # values the app never writes but an additive restore copies as they are (no CHECK on the column): every form keeps them
    news = [r[0] for r in s.execute(text("SELECT id FROM articles WHERE content LIKE '%news%' AND id > 3 ORDER BY id LIMIT 6"))]
    for i, odd in zip(news, ("'true'", "'false'", "2", "0.5", "-1", "x'01'"), strict=True):
        s.execute(text(f"UPDATE articles SET quarantined = {odd} WHERE id = {int(i)}"))  # nosec B608 # fixed test values
    s.info["odd_ids"] = set(news)
    s.commit()
    ensure_fts(engine)
    s.execute(text("INSERT INTO article_fts(article_fts) VALUES ('rebuild')"))
    s.commit()
    # ids the FTS index still lists but the table no longer holds: the resolve must drop them in both forms
    s.execute(text("DELETE FROM articles WHERE id IN (3, 77, 150)"))
    s.commit()
    return s


def _run(s, **kw):
    got, total = _query_articles(
        s, query=kw.pop("query", "news"), source=None, start_date=None, end_date=None,
        language=None, tags=None, limit=kw.pop("limit", None), offset=kw.pop("offset", 0), **kw,
    )
    return [a.id for a in got], total


def _force(monkeypatch, form: str):
    import src.api.fts_resolve as fr

    real = getattr(fr.use_index_form, "_real", fr.use_index_form)
    if form == "index":
        monkeypatch.setattr(fr, "use_index_form", real)
        monkeypatch.setattr(fr, "INDEX_FORM_MIN_IDS", 0)
        monkeypatch.setattr(fr, "INDEX_FORM_RATIO", 10**9)
    else:
        # the id-only seek takes no size threshold, so the row form is forced by refusing every index
        def never(*a, **k):
            return None

        never._real = real  # type: ignore[attr-defined]
        monkeypatch.setattr(fr, "use_index_form", never)


def _forms_seen(monkeypatch):
    import src.api.fts_resolve as fr

    seen: list[str] = []
    real = fr.resolve_rows

    def spy(*a, **k):
        rows, form = real(*a, **k)
        seen.append(form)
        return rows, form

    monkeypatch.setattr(fr, "resolve_rows", spy)
    return seen


def _all_orders(s, monkeypatch, form: str) -> dict:
    _force(monkeypatch, form)
    out = {}
    for sort in _SORTS:
        for direction in ("asc", "desc"):
            out[(sort, direction)] = _run(s, sort_by=None if sort == "relevance" else sort, sort_dir=direction)
    out["page"] = _run(s, sort_by="date", sort_dir="desc", limit=7, offset=5)
    return out


def test_index_form_and_row_form_list_the_same_articles_in_the_same_order(store, monkeypatch):
    seen = _forms_seen(monkeypatch)
    rows_form = _all_orders(store, monkeypatch, "rows")
    assert set(seen) == {"rows"}
    seen.clear()
    index_form = _all_orders(store, monkeypatch, "index")
    assert set(seen) == {"index"}
    assert index_form == rows_form
    ids, total = rows_form[("date", "desc")]
    assert total == len(ids) > 100
    # quarantined rows are out, never-judged (NULL) rows are in, deleted rows are gone
    flags = dict(store.execute(text("SELECT id, quarantined FROM articles")).all())
    assert all(flags[i] is not True and flags[i] != 1 for i in ids)
    assert any(flags[i] is None for i in ids)
    assert not {3, 77, 150} & set(ids)
    assert len(store.info["odd_ids"]) == 6 and store.info["odd_ids"] <= set(ids)  # an odd stored value is not 1: kept


def test_the_choice_follows_the_threshold_on_both_sides(store, monkeypatch):
    import src.api.fts_resolve as fr

    seen = _forms_seen(monkeypatch)
    n_match = len(_run(store)[0])
    seen.clear()
    monkeypatch.setattr(fr, "INDEX_FORM_RATIO", 1)
    monkeypatch.setattr(fr, "INDEX_FORM_MIN_IDS", 0)
    below = _run(store, sort_by="date")  # matches < max(id): the row form
    monkeypatch.setattr(fr, "INDEX_FORM_RATIO", 10**9)
    monkeypatch.setattr(fr, "INDEX_FORM_MIN_IDS", n_match + 50)  # FTS candidates exceed the matches by the quarantined/deleted ones
    under_min = _run(store, sort_by="date")
    monkeypatch.setattr(fr, "INDEX_FORM_MIN_IDS", 1)
    above = _run(store, sort_by="date")
    assert seen == ["rows", "rows", "index"]
    assert below == under_min == above


def test_filters_and_included_quarantined_items_take_the_row_form(store, monkeypatch):
    from src.api.search_filters import AdvancedSearch

    seen = _forms_seen(monkeypatch)
    _force(monkeypatch, "index")
    got, _ = _query_articles(
        store, query="news", source=None, start_date=None, end_date=None, language="fr", tags=None,
        limit=None, offset=0, sort_by="date",
    )
    assert got and all(a.language == "fr" for a in got)
    incl = _run(store, sort_by="date", adv=AdvancedSearch(include_quarantined=True))
    assert seen == ["rows", "rows"]
    assert len(incl[0]) > len(_run(store, sort_by="date")[0])


@pytest.mark.parametrize("index", ["idx_article_published_at", "idx_article_quarantined", "idx_article_title_nocase"])
def test_a_missing_index_takes_the_row_form_and_still_answers(store, monkeypatch, index):
    sort = {"idx_article_published_at": "date", "idx_article_quarantined": None, "idx_article_title_nocase": "title"}[index]
    _force(monkeypatch, "rows")
    want = _run(store, sort_by=sort, sort_dir="asc")
    store.execute(text(f"DROP INDEX {index}"))  # nosec B608 - a fixed test name
    store.commit()
    seen = _forms_seen(monkeypatch)
    _force(monkeypatch, "index")
    assert _run(store, sort_by=sort, sort_dir="asc") == want
    assert seen == ["rows"]


def test_the_index_form_reads_no_table_row():
    """The plan of every index statement scans its index as COVERING: no article row is read."""
    import src.api.fts_resolve as fr
    from src.database.maintenance import ensure_hot_indexes

    engine = app_sqlite_engine(":memory:", future=True)
    Base.metadata.create_all(engine)
    ensure_hot_indexes(engine)
    with engine.connect() as c:
        for sort in _SORTS:
            stmt = fr._index_statement(sort, fr.index_for(sort))
            plan = [r[3] for r in c.execute(text("EXPLAIN QUERY PLAN " + str(stmt)), {"ids": "[1,2]"})]
            assert any(f"USING COVERING INDEX {fr.index_for(sort)}" in p for p in plan), (sort, plan)
            assert not any(p.startswith("SCAN articles") and "COVERING" not in p for p in plan), (sort, plan)
            if fr.index_for(sort) == fr._ID_ONLY_INDEX:  # relevance, keyword_count: seeks, never a scan of the index
                assert sum("(quarantined=? AND rowid=?)" in p for p in plan) == 2, (sort, plan)
                assert sum("idx_article_quarantined (quarantined" in p for p in plan) == 5, (sort, plan)  # + 3 ranges
                assert not any(p.startswith("SCAN a") for p in plan), (sort, plan)


def test_every_sort_column_has_an_index_form():
    """A sort added to main.py's sort columns without an index here would get id-only rows and fail on the value."""
    import src.api.fts_resolve as fr
    from src.api.main import _SORT_COLUMNS

    assert set(_SORT_COLUMNS) | {"source"} <= set(fr._INDEX_FOR)


def test_relevance_takes_the_seek_at_any_size(store, monkeypatch):
    """The id-only seek reads two index entries per match, never the corpus, so no threshold holds it back."""
    import src.api.fts_resolve as fr

    seen = _forms_seen(monkeypatch)
    monkeypatch.setattr(fr, "INDEX_FORM_MIN_IDS", 10**9)
    got = _run(store, limit=None)
    assert seen == ["index"] and got[1] == len(got[0]) > 0
    assert _run(store, sort_by="date") and seen[-1] == "rows"  # a value sort still waits for the threshold
