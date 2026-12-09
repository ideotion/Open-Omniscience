"""Row 797: the imported-newsletter count, the undo and the removal find their articles through existing indexes.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``_newsletter_article_ids`` (the count and the removal) and the attach undo filtered on
``articles.newsletter_attached_via``, a column with no index, so SQLite walked every article row, each carrying its text:
the count took 384 s in a field bundle. The attached articles are now read from the e-mail range of
``idx_article_canonical_url`` (the range row 788 gave the attach summary) and the bucket articles from
``idx_article_source_id``. No schema change: a partial index on the column is a first-bump item.

The removal deletes and the undo moves articles, so WHAT they find must not change. Held here: the ids found are the ids
the old statement found, on a store with newsletters and articles that only look like e-mails (``imap:`` URLs without an
attach record, ``IMAP:``, ``imap;``, ``mailto:``, an empty attach record, an empty message id); the removal deletes exactly
the old set and the undo moves exactly the old set; and the plan of every statement they run SEARCHes an index (the old
statements' plans SCAN the table, shown beside them).

The one stated limit (the same as row 788's): an article with an attach record whose canonical URL does not start with
``imap:`` is no longer found. Nothing in the tree writes such a row; the last test shows the limit as it is, and
``tests/test_newsletter_attach_summary_row788.py`` holds the import to ``imap:`` canonical URLs.

NOT MEASURED HERE: a store of the field's size. On a plaintext synthetic store of 500,000 articles (see the PR) the old
statement and the new reads were timed outside the suite.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, or_, text
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Source
from src.ingest import email as email_mod
from src.ingest.email import (
    NEWSLETTER_SOURCE_DOMAINS,
    _newsletter_article_ids,
    count_imported_newsletters,
)
from tests._app_engine import app_sqlite_engine

# (canonical_url, newsletter_attached_via) for the edge rows, on a WEB source (id 3) unless the third item says otherwise.
_EDGES: list[tuple[str, str | None, int]] = [
    ("imap:<looks-like-mail@x>", None, 3),  # an e-mail-like URL with no attach record, outside the buckets: not a newsletter
    ("IMAP:<upper@x>", None, 3),  # SQLite compares bytes: outside the range, and not a newsletter either way
    ("imap;<after@x>", None, 3),  # the range's upper bound itself
    ("imap", None, 3),  # below the range
    ("imap:\U0010ffff", None, 3),  # the highest code point inside the range, no record: not found
    ("mailto:someone@x.test", None, 3),
    ("pop3:<m@x>", None, 3),
    ("imap:", "attach-exact:host", 4),  # an empty message id, attached: found
    ("imap:<empty-via@x>", "", 4),  # an EMPTY attach record is NOT NULL: found by both
    ("imap:\U0010ffff-attached", "attach-alias:www", 4),
    ("https://legacy.test/bucket-article", None, 1),  # a bucket article with a web URL: found through its source
    ("https://legacy.test/mailbox-article", None, 2),
]


def _store(*, web: int = 600, bucket: int = 90, attached: int = 60, with_buckets: bool = True, edges: bool = True):
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True)()
    if with_buckets:
        session.add(Source(name="Imported newsletters (.eml)", domain="newsletters.import.local", enabled=False,
                           source_type="newsletter"))
        session.add(Source(name="Mailbox", domain="mailbox.import.local", enabled=False, source_type="newsletter"))
    else:  # ids 1 and 2 stay web sources: no bucket exists, only attached newsletters
        session.add(Source(name="W1", domain="w1.test", enabled=True))
        session.add(Source(name="W2", domain="w2.test", enabled=True))
    session.add(Source(name="Web", domain="news.test", enabled=True))
    session.add(Source(name="BBC", domain="bbc.com", enabled=True))
    session.add(Source(name="Created", domain="created.example", enabled=False, source_type="newsletter"))
    session.commit()
    now = datetime.now(UTC)
    rows: list[tuple[str, str | None, int]] = []
    rows += [(f"https://news.test/a/{i}", None, 3 + i % 2) for i in range(web)]
    rows += [(f"imap:<b{i}@x>", None, 1 + i % 2) for i in range(bucket)]
    rows += [(f"imap:<t{i}@x>", "new-email-source:registrable" if i % 3 == 0 else "attach-exact:host", 4 + i % 2)
             for i in range(attached)]
    if edges:
        rows += _EDGES
    # Interleave so that id order says nothing about kind.
    rows = rows[::2] + rows[1::2]
    if not rows:
        return engine, session
    session.execute(Article.__table__.insert(), [
        {"url": c, "canonical_url": c, "source_id": sid, "title": f"T{i}", "content": f"body {i}", "hash": f"h{i}",
         "word_count": 2, "created_at": now, "updated_at": now, "newsletter_attached_via": via}
        for i, (c, via, sid) in enumerate(rows)
    ])
    session.commit()
    return engine, session


def _old_ids(session) -> list[int]:
    """The statement as it stood before row 797, verbatim in effect."""
    src_ids = [s for (s,) in session.query(Source.id).filter(Source.domain.in_(NEWSLETTER_SOURCE_DOMAINS))]
    clauses = [Article.newsletter_attached_via.isnot(None)]
    if src_ids:
        clauses.append(Article.source_id.in_(src_ids))
    return [a for (a,) in session.query(Article.id).filter(or_(*clauses))]


def _statements(engine, call) -> list[tuple[str, object]]:
    seen: list[tuple[str, object]] = []

    def _note(_conn, _cursor, statement, parameters, _context, _many):
        seen.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", _note)
    try:
        call()
    finally:
        event.remove(engine, "before_cursor_execute", _note)
    return seen


def _plan(session, statement, parameters) -> list[str]:
    raw = session.connection().connection.driver_connection
    return [r[3] for r in raw.execute("EXPLAIN QUERY PLAN " + statement, parameters)]


def _article_reads(seen) -> list[tuple[str, object]]:
    return [(s, p) for s, p in seen if s.lstrip().upper().startswith("SELECT") and "FROM articles" in s]


@pytest.mark.parametrize("with_buckets", [True, False])
def test_the_ids_found_are_the_ids_the_old_statement_found(with_buckets):
    _engine, session = _store(with_buckets=with_buckets)
    old = _old_ids(session)
    new = _newsletter_article_ids(session)
    assert new == sorted(old) and len(set(new)) == len(new)
    assert count_imported_newsletters(session) == len(old)
    # The store holds what the claim needs: bucket articles, attached ones, and e-mail-like rows that are neither.
    expected = (90 + 2 if with_buckets else 0) + 60 + 3
    assert len(old) == expected, len(old)
    by_url = dict(session.query(Article.canonical_url, Article.id))
    for url in ("imap:<looks-like-mail@x>", "IMAP:<upper@x>", "imap;<after@x>", "imap", "imap:\U0010ffff",
                "mailto:someone@x.test", "pop3:<m@x>"):
        assert by_url[url] not in new, url
    for url in ("imap:", "imap:<empty-via@x>", "imap:\U0010ffff-attached"):
        assert by_url[url] in new, url


def test_an_empty_store_and_a_store_without_newsletters_find_nothing():
    _engine, session = _store(web=0, bucket=0, attached=0, edges=False)
    assert _newsletter_article_ids(session) == [] == _old_ids(session)
    _engine, session = _store(web=50, bucket=0, attached=0, with_buckets=False, edges=False)
    assert _newsletter_article_ids(session) == [] == _old_ids(session)


@pytest.mark.parametrize("analyzed", [False, True])
def test_the_count_reads_only_indexes_and_the_old_statement_walked_the_table(analyzed):
    engine, session = _store(web=3_000, bucket=200, attached=150)
    if analyzed:
        session.execute(text("ANALYZE"))
        session.commit()
    seen = _article_reads(_statements(engine, lambda: _newsletter_article_ids(session)))
    assert len(seen) == 2, seen
    plans = [_plan(session, s, p) for s, p in seen]
    for plan in plans:
        assert len(plan) == 1 and plan[0].startswith("SEARCH articles USING "), plans
    assert any("idx_article_canonical_url (canonical_url>? AND canonical_url<?)" in p[0] for p in plans), plans
    assert any("(source_id=?)" in p[0] for p in plans), plans
    old = _article_reads(_statements(engine, lambda: _old_ids(session)))
    assert len(old) == 1
    assert any(line.startswith("SCAN articles") for line in _plan(session, *old[0])), "the BEFORE plan no longer scans"


def test_the_removal_deletes_exactly_the_articles_the_old_statement_found():
    from src.ingest.email import delete_imported_newsletters

    _engine, session = _store()
    every = {a for (a,) in session.query(Article.id)}
    old = set(_old_ids(session))
    out = delete_imported_newsletters(session)
    assert out["removed_articles"] == len(old)
    assert {a for (a,) in session.query(Article.id)} == every - old
    assert _newsletter_article_ids(session) == []


def test_the_undo_moves_exactly_the_articles_the_old_statement_found_and_reads_an_index():
    from src.api.ingestion import newsletter_attach_undo

    engine, session = _store(web=2_000, bucket=100, attached=80)
    session.execute(text("ANALYZE"))
    session.commit()
    before = {int(a): (sid, via) for a, sid, via in session.query(Article.id, Article.source_id,
                                                                    Article.newsletter_attached_via)}
    moved_old = {a for (a,) in session.query(Article.id).filter(Article.newsletter_attached_via.isnot(None))}
    seen = _statements(engine, lambda: newsletter_attach_undo(db=session))
    bucket_id = session.query(Source.id).filter(Source.domain == "newsletters.import.local").scalar()
    after = {int(a): (sid, via) for a, sid, via in session.query(Article.id, Article.source_id,
                                                                   Article.newsletter_attached_via)}
    assert after.keys() == before.keys()
    changed = {a for a in before if before[a] != after[a]}
    assert changed == {a for a in moved_old if before[a] != (bucket_id, None)}
    assert all(after[a] == (bucket_id, None) for a in moved_old)
    reads = [(s, p) for s, p in _article_reads(seen) if "newsletter_attached_via IS NOT NULL" in s]
    assert len(reads) == 1, reads
    plan = _plan(session, *reads[0])
    assert plan == ["SEARCH articles USING INDEX idx_article_canonical_url (canonical_url>? AND canonical_url<?)"], plan


def test_the_one_stated_limit_an_attach_record_outside_the_email_range_is_not_found():
    """No writer in the tree makes this row; if one ever does, the count, the undo and the removal miss it. Shown, not
    hidden: the old statement found it."""
    _engine, session = _store(web=5, bucket=0, attached=0, with_buckets=False, edges=False)
    now = datetime.now(UTC)
    session.execute(Article.__table__.insert(), [{
        "url": "https://x.test/odd", "canonical_url": "https://x.test/odd", "source_id": 4, "title": "odd",
        "content": "odd", "hash": "odd", "word_count": 1, "created_at": now, "updated_at": now,
        "newsletter_attached_via": "attach-exact:host",
    }])
    session.commit()
    assert len(_old_ids(session)) == 1 and _newsletter_article_ids(session) == []


def test_the_import_spells_its_canonical_urls_with_the_prefix_the_range_covers():
    assert email_mod.EMAIL_CANONICAL_PREFIX == "imap:"
    assert email_mod.EMAIL_CANONICAL_LO == email_mod.EMAIL_CANONICAL_PREFIX
    assert email_mod.EMAIL_CANONICAL_PREFIX[:-1] + chr(ord(":") + 1) == email_mod.EMAIL_CANONICAL_HI
    assert 'f"{EMAIL_CANONICAL_PREFIX}{parsed.message_id}"' in inspect.getsource(email_mod.ingest_emails)
