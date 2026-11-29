"""Row 506: a page of articles loads its sources in one statement, not one per source.

``_article_row`` reads ``a.source`` for every row; with the relationship's default lazy load that was
one SELECT per distinct source on the page (row 492 measured 3-128 ms for 50 rows on an encrypted
1M-article file). The page loader now brings the sources with the rows. The rows it returns, and the
dicts drawn from them, are unchanged. ``src.api.main`` needs the crypto extra, so these run in CI.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

try:
    from src.api.main import _article_row, _load_articles_in_order, _query_articles  # noqa: E402

    _HAVE_MAIN = True
except BaseException:  # noqa: BLE001  # pragma: no cover - crypto extra/native ext absent in the bare sandbox
    _HAVE_MAIN = False

from src.database.models import Article, Base, Source  # noqa: E402
from tests._app_engine import app_sqlite_engine

pytestmark = pytest.mark.skipif(not _HAVE_MAIN, reason="src.api.main needs the crypto extra (runs in CI)")


@pytest.fixture()
def store():
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    srcs = [Source(name=f"S{i}", domain=f"s{i}.test", source_type="news" if i % 2 else None) for i in range(30)]
    s.add_all(srcs)
    s.commit()
    t0 = datetime(2026, 1, 1)
    for i in range(60):
        s.add(Article(url=f"https://p/{i}", canonical_url=f"https://p/{i}", source_id=srcs[i % 30].id, title=f"t{i}",
                      content="page story", hash=f"{i:064d}", published_at=t0 + timedelta(hours=i)))
    s.commit()
    s.expire_all()
    return s, engine


def _count_statements(engine, fn):
    seen: list[str] = []

    def on(conn, cursor, statement, *a):  # noqa: ANN001
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", on)
    try:
        out = fn()
    finally:
        event.remove(engine, "before_cursor_execute", on)
    return out, seen


def test_a_page_reads_its_sources_in_one_statement(store):
    s, engine = store
    ids = [a.id for a in s.query(Article.id).order_by(Article.id.desc()).limit(50)]
    s.expire_all()

    def page():
        rows = _load_articles_in_order(s, ids)
        return [_article_row(a) for a in rows]

    out, stmts = _count_statements(engine, page)
    assert len(out) == 50 and [r["id"] for r in out] == ids
    source_reads = [q for q in stmts if "FROM sources" in q]
    assert len(source_reads) == 1, source_reads  # was one per distinct source (30)
    assert len(stmts) <= 3, stmts


def test_rows_are_the_same_as_a_lazy_load(store):
    s, _engine = store
    ids = [a.id for a in s.query(Article.id).order_by(Article.id.desc()).limit(50)]
    s.expire_all()
    eager = [_article_row(a) for a in _load_articles_in_order(s, ids)]
    s.expire_all()
    lazy = [_article_row(a) for a in (s.get(Article, i) for i in ids)]
    assert eager == lazy


def test_the_search_and_browse_page_take_the_same_path(store):
    s, engine = store
    s.expire_all()

    def browse():
        got, _total = _query_articles(s, query=None, source=None, start_date=None, end_date=None, language=None,
                                      tags=None, limit=50, offset=0)
        return [_article_row(a) for a in got]

    out, stmts = _count_statements(engine, browse)
    assert len(out) == 50
    assert len([q for q in stmts if "FROM sources" in q]) == 1
