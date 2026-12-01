"""Row 570: the share the articles queued for screening put into the keyword counters is read without a statement per 900
keyword ids.

``pending_keyword_contributions(session, kids)`` is called by the keyword hover and the mind map with every co-occurring
keyword, about a million on a 300k-article store. Each 900-id statement read those keywords' mention rows before it could
find no queued article among them: 1,153 statements and 76% of a hover's 2.2 s (row 565's scorecard, lane F's healed
store). Now an empty queue answers at once from one probe, and a long list is read once from the queued articles' side.
Every figure is the one the per-keyword statements gave, which the reference below recomputes on the old shape.
"""

from __future__ import annotations

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from src.analytics import quarantine_scope as qs
from src.database.models import Article, Base
from tests._app_engine import app_sqlite_engine

N_KEYWORDS = 2000  # more than two 900-id slices


@pytest.fixture
def db(tmp_path):
    eng = app_sqlite_engine(tmp_path / "c.db")
    Base.metadata.create_all(eng)
    s = Session(eng)
    s.execute(text("INSERT INTO sources (id, name, domain) VALUES (1, 's', 'a.test')"))
    for i in range(1, 41):
        s.add(Article(id=i, source_id=1, title=f"t{i}", url=f"https://x.test/{i}", canonical_url=f"https://x.test/{i}",
                      content="c", hash=f"{i:064d}"))
    s.flush()
    s.execute(text("INSERT INTO keywords (id, term, normalized_term) VALUES " + ", ".join(
        f"({k}, 'k{k}', 'k{k}')" for k in range(1, N_KEYWORDS + 1))))
    rows = []
    for aid in range(1, 41):
        for j in range(1, 30):
            kid = (aid * 37 + j * 101) % N_KEYWORDS + 1
            rows.append({"k": kid, "a": aid, "c": (aid + j) % 5 + 1})
    s.execute(text("INSERT OR IGNORE INTO keyword_mentions (keyword_id, article_id, count) VALUES (:k, :a, :c)"), rows)
    s.commit()
    yield s
    s.close()
    eng.dispose()


def _queue(s: Session, ids) -> None:
    for a in ids:
        s.execute(text("INSERT INTO screening_pending (article_id) VALUES (:a)"), {"a": a})
    s.commit()


def _reference(s: Session, keyword_ids) -> dict[int, tuple[int, int]]:
    """The old shape: one statement per keyword, over the queued, unquarantined articles' mention rows."""
    out = {}
    for k in sorted(set(keyword_ids)):
        men, arts = s.execute(text(
            "SELECT sum(count), count(DISTINCT article_id) FROM keyword_mentions WHERE keyword_id = :k"
            " AND article_id IN (SELECT article_id FROM screening_pending)"
            " AND article_id NOT IN (SELECT id FROM articles WHERE quarantined IS 1)"), {"k": k}).one()
        if arts:
            out[k] = (int(men), int(arts))
    return out


def _count_mention_reads(s: Session):
    seen: list[str] = []

    def hook(conn, cur, st, params, ctx, many):  # noqa: ANN001
        if "keyword_mentions" in st:
            seen.append(st)

    event.listen(s.get_bind(), "before_cursor_execute", hook)
    return seen, lambda: event.remove(s.get_bind(), "before_cursor_execute", hook)


def test_an_empty_queue_reads_no_mention_row(db):
    seen, stop = _count_mention_reads(db)
    try:
        assert qs.pending_keyword_contributions(db, range(1, N_KEYWORDS + 1)) == {}
        assert qs.pending_keyword_contributions(db) == {}
    finally:
        stop()
    assert seen == [], f"{len(seen)} statements read keyword_mentions with nothing queued"


@pytest.mark.parametrize("quarantine", [False, True])
def test_a_long_list_is_one_read_with_the_per_keyword_figures(db, quarantine):
    _queue(db, range(5, 26))
    if quarantine:
        db.execute(text("UPDATE articles SET quarantined = 1 WHERE id IN (7, 8)"))
        db.commit()
    kids = list(range(1, N_KEYWORDS + 1, 2))  # 1,000 ids: past one slice, and half the keywords left out
    seen, stop = _count_mention_reads(db)
    try:
        got = qs.pending_keyword_contributions(db, kids)
    finally:
        stop()
    assert got == _reference(db, kids)
    assert got and all(k % 2 == 1 for k in got)
    assert len(seen) == 1, f"{len(seen)} statements read keyword_mentions for {len(kids)} keyword ids"


def test_a_short_list_and_no_list_give_the_per_keyword_figures(db):
    _queue(db, [3, 4, 9, 40])
    kids = [k for k in range(1, N_KEYWORDS + 1) if k % 7 == 0][:120]
    assert qs.pending_keyword_contributions(db, kids) == _reference(db, kids)
    assert qs.pending_keyword_contributions(db, iter(kids)) == _reference(db, kids), "a generator is read once only"
    assert qs.pending_keyword_contributions(db) == _reference(db, range(1, N_KEYWORDS + 1))
    assert qs.pending_keyword_contributions(db, []) == {}


def test_the_slice_bound_stays_under_sqlites_variable_floor():
    assert qs._KEYWORD_SLICE <= 999
