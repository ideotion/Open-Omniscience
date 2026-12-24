"""The Sources report reads the whole history as flat columns, not a list of ArticleStat (row 1291).

Row 1115 moved the background qualification cohort onto ``collect_article_columns``. The Sources report
(``audit_sources``, the diagnostics /sources route) still called ``per_source_metrics(session)`` with no stats,
which read the whole history as a list of ``ArticleStat``: about 640 bytes an article, so roughly 1.2 GB on the
1.88 M-article library whose machine was killed out of memory.

What is pinned here:

* SAME REPORT. The report built from the columns is the report built from the list.
* NO LIST. A whole-history report never calls ``collect_article_stats`` for the whole corpus; a scoped call
  (``source_ids``) still takes the list, whose order its callers rely on.
* MEMORY. The report's peak grows far less per added article than the list form's did.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import tracemalloc

from src.analytics import source_audit as sa
from src.analytics import source_quality as sq
from tests.test_qualification_cohort_compact import _list_form, _store_with_edge_rows, _synthetic_store


def test_the_report_from_the_columns_is_the_report_from_the_list(monkeypatch):
    s = _store_with_edge_rows()
    new = sa.audit_sources(s, min_articles=1, cohort_floor=1)
    new_per = sa.per_source_metrics(s)
    with monkeypatch.context() as m:
        _list_form(m)
        old = sa.audit_sources(s, min_articles=1, cohort_floor=1)
        old_per = sa.per_source_metrics(s)
    assert new == old
    assert new_per == old_per
    # Anti-vacuity: the report really judges sources, and some article really is an outlier.
    assert new_per and any(m["outlier_rate"] > 0 for m in new_per.values())


def test_the_whole_history_report_never_builds_the_list(monkeypatch):
    s = _store_with_edge_rows()
    whole: list[dict] = []
    real = sq.collect_article_stats

    def spy(session, **kw):
        if kw.get("source_ids") is None:
            whole.append(kw)
        return real(session, **kw)

    monkeypatch.setattr(sq, "collect_article_stats", spy)
    sa.audit_sources(s)
    sa.per_source_metrics(s)
    assert whole == []
    # A window still takes the list (its created_at order decides language ties).
    from datetime import datetime
    sa.per_source_metrics(s, since=datetime(2025, 1, 1))
    assert len(whole) == 1


def _report_peak(n: int) -> int:
    s = _synthetic_store(n)
    tracemalloc.start()
    try:
        sa.audit_sources(s, with_furniture=False)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        s.close()


def test_the_report_peak_grows_far_less_than_the_list_did_per_article():
    """The list form grew by about 1,175 bytes an added article (row 1115's measure of the same read)."""
    small, large = 3_000, 9_000
    per_article = (_report_peak(large) - _report_peak(small)) / (large - small)
    assert per_article < 450, f"the report peak grew {per_article:.0f} bytes per added article"
