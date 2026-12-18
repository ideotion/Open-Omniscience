"""The whole-corpus qualification cohort is held as flat columns, not a list of ArticleStat (row 1115).

Field observation behind it (the 2026-12-16 diagnostics, 1.88 M articles, a machine of 1 to 4.8 GB killed out of
memory ten times): ``source_audit.frozen_cohort`` read the whole corpus as a list of ``ArticleStat``, about 640
bytes an article with its metrics dict, URL and row, plus one keyword-count dict entry per article from an
unscoped GROUP BY, plus one outlier record (about 1.5 KB of dicts) for two articles in five. Measured with
tracemalloc on a synthetic plaintext store, the cohort's peak grew by about 1,175 bytes for every added article.

What is pinned here:

* SAME RESULT. The cohort built from the columns is the cohort built from the list, field for field, over the
  whole history and over a window, with a quarantined article and an article with no word count and one in an unsegmented language in the store.
* SAME STATS. Read back, the columns are the list's stats in the same order; only the URL is not kept.
* A WINDOW KEEPS THE LIST, whose created_at order decides per-source language ties.
* MEMORY. The peak's growth per added article stays under a bound far below the list form's.
* THE PAUSE. The streamed pass keeps the list form's pause contract.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import random
import tracemalloc
from datetime import datetime, timedelta

import pytest

from src.analytics import source_audit as sa
from src.analytics import source_quality as sq
from src.catalog.qualification import TRIAL_MIN_ARTICLES
from src.database.models import Article, Keyword, KeywordMention, Source
from tests.test_qualification_frozen_cohort import _mixed_corpus
from tests.test_source_qualification import _engine_session

_OLD = datetime(2020, 1, 1)


def _store_with_edge_rows():
    """The parity corpus, plus the rows a stream could treat differently from the list: a quarantined article,
    an article with no word count, one in an unsegmented language, and a few articles stored long ago (so a
    window leaves some out)."""
    s, bad_id, good_id = _mixed_corpus()
    arts = s.query(Article).order_by(Article.id).all()
    arts[0].quarantined = True
    for a in arts[1::8]:
        a.created_at = _OLD
    arts[2].word_count = None
    arts[4].language = "zh"
    s.commit()
    return s


def _list_form(monkeypatch):
    """The cohort as it was built before row 1115: the whole corpus read as a list."""
    monkeypatch.setattr(sq, "collect_article_columns",
                        lambda session, **kw: sq.collect_article_stats(session, **kw))


@pytest.mark.parametrize("since", [None, datetime(2025, 1, 1)])
def test_the_cohort_from_the_columns_is_the_cohort_from_the_list(monkeypatch, since):
    s = _store_with_edge_rows()
    new = sa.frozen_cohort(s, min_articles=TRIAL_MIN_ARTICLES, since=since)
    with monkeypatch.context() as m:
        _list_form(m)
        old = sa.frozen_cohort(s, min_articles=TRIAL_MIN_ARTICLES, since=since)
    assert new == old
    # Anti-vacuity: the cohort really judges something, and the window really leaves articles out.
    assert new["per_source"] and new["cohort"]["baselines"]
    assert any(m["outlier_rate"] > 0 for m in new["per_source"].values())
    if since is not None:
        assert new["articles"] < sa.frozen_cohort(s, min_articles=TRIAL_MIN_ARTICLES)["articles"]


def test_the_columns_read_back_the_lists_stats_in_the_same_order():
    s = _store_with_edge_rows()
    listed = sq.collect_article_stats(s)
    cols = sq.collect_article_columns(s)
    assert len(cols) == len(listed) > 0
    assert [vars(a) for a in cols] == [vars(a) | {"url": None} for a in listed]
    assert any(a.word_count is None for a in cols) and any(a.unsegmented for a in cols)


def test_the_whole_cohort_never_builds_the_list(monkeypatch):
    """The structural half of the memory claim: only the bounded sample may still take the list form."""
    s, _bad, _good = _mixed_corpus()
    calls: list[int | None] = []
    real = sq.collect_article_stats

    def spy(session, **kw):
        if kw.get("source_ids") is None:
            calls.append(kw.get("recent_limit"))
        return real(session, **kw)

    monkeypatch.setattr(sq, "collect_article_stats", spy)
    sa.frozen_cohort(s, min_articles=TRIAL_MIN_ARTICLES)
    assert calls == []
    sa.frozen_cohort(s, min_articles=TRIAL_MIN_ARTICLES, sample_articles=10)
    assert calls == [10]


def _synthetic_store(n: int):
    s = _engine_session()
    rng = random.Random(7)
    srcs = [Source(name=f"S{i}", domain=f"s{i}.example", source_type="news", language="en", region="gb",
                   enabled=True) for i in range(50)]
    s.add_all(srcs)
    kws = [Keyword(term=f"k{i}", normalized_term=f"k{i}") for i in range(500)]
    s.add_all(kws)
    s.flush()
    s.bulk_insert_mappings(Article, [  # type: ignore[arg-type]
        {"id": i + 1, "url": f"http://s.example/a/rather/long/path/{i}", "canonical_url": f"http://c/{i}",
             "source_id": srcs[i % 50].id, "content": "x", "hash": f"h{i}", "word_count": rng.randint(50, 2000),
             "language": "en", "title": "t"}
        for i in range(n)
    ])
    s.bulk_insert_mappings(KeywordMention, [  # type: ignore[arg-type]
        {"keyword_id": kws[k].id, "article_id": i + 1, "count": rng.randint(1, 9)}
        for i in range(n) for k in rng.sample(range(500), 4)
    ])
    s.commit()
    return s


def _peak(n: int) -> int:
    s = _synthetic_store(n)
    tracemalloc.start()
    try:
        sa.frozen_cohort(s, with_furniture=False)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        s.close()


def test_the_cohort_peak_grows_far_less_than_the_list_did_per_article():
    """Measured here: about 210 bytes an added article (the columns, the baselines' doubles, the outlier id sets),
    where the list form grew by about 1,175. The bound sits between them, so the list coming back fails it."""
    small, large = 3_000, 9_000
    per_article = (_peak(large) - _peak(small)) / (large - small)
    assert per_article < 450, f"the cohort peak grew {per_article:.0f} bytes per added article"


@pytest.fixture()
def eager_pause_checks(monkeypatch):
    monkeypatch.setattr(sq, "_PAUSE_CHECK_EVERY", 1)


def test_the_streamed_pass_raises_scan_paused_and_returns_nothing_partial(eager_pause_checks):
    s, _bad, _good = _mixed_corpus()
    calls = {"n": 0}

    def _second() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    with pytest.raises(sq.ScanPaused):
        sq.collect_article_columns(s, should_pause=_second)
    with pytest.raises(sq.ScanPaused):
        sa.frozen_cohort(s, should_pause=lambda: True)


def test_the_streamed_pass_consults_the_callback_once_per_article(eager_pause_checks):
    s, _bad, _good = _mixed_corpus()
    consults = {"n": 0}

    def _never() -> bool:
        consults["n"] += 1
        return False

    out = sq.collect_article_columns(s, should_pause=_never)
    assert consults["n"] == len(out) > 0


def test_a_small_streamed_pass_is_deliberately_not_checked():
    s, _bad, _good = _mixed_corpus()
    calls: list[int] = []
    out = sq.collect_article_columns(s, should_pause=lambda: calls.append(1) or True)
    assert len(out) and calls == []


def test_a_windowed_cohort_keeps_the_list_and_its_order(monkeypatch):
    """A ``since`` window keeps the list form: its statement answers in created_at order, which decides
    per-source language ties, so a stream in id order could judge a merged store differently (read B on #2717).
    Pinned on a store whose created_at runs against id, with a source whose two languages tie."""
    s = _store_with_edge_rows()
    src = s.query(Source).first()
    base = datetime(2025, 6, 1)
    for i, lang in enumerate(["fr", "de", "fr", "de"]):
        s.add(Article(url=f"http://tie/{i}", canonical_url=f"http://tie/{i}", source_id=src.id, content="x",
                      hash=f"tie{i}", word_count=200, language=lang, title="t",
                      created_at=base - timedelta(days=i)))  # later id, earlier created_at
    s.commit()
    calls: list[int] = []
    real_columns = sq.collect_article_columns
    monkeypatch.setattr(sq, "collect_article_columns", lambda session, **kw: calls.append(1) or real_columns(session, **kw))
    new = sa.frozen_cohort(s, min_articles=TRIAL_MIN_ARTICLES, since=datetime(2025, 1, 1))
    assert calls == []
    assert [st.article_id for st in sq.collect_article_stats(s, since=datetime(2025, 1, 1))] != sorted(
        st.article_id for st in sq.collect_article_stats(s, since=datetime(2025, 1, 1))
    ), "the fixture's created_at must run against id, or this proves nothing"
    assert new["per_source"]
