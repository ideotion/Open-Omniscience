"""Row 788: the newsletter attach summary reads a bounded range of an existing index, under a deadline, and says "not counted".

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``GET /api/newsletters/attach/summary`` filtered on ``articles.newsletter_attached_via`` alone, a column with no index, so
SQLite walked every article row (each carries its text) at every opening of Settings, with no deadline: field diagnostics
measured 19.6 minutes for one call on a store of 33 GB and 5.4 s on one of 1,300 articles. No index can be added before the
next schema change, so the read now stays inside the range of the canonical-URL index that holds the imported e-mails, runs
under the heavy reads' statement deadline, and answers "not counted" (never a zero) when it is cut.

What is held here: the plan of the statement the route really runs (with and without statistics); that the figures are the
ones the old statement gave; the fact the range rests on (the import writes ``imap:`` canonical URLs); the real deadline at
a tiny value over enough rows; and the page's "not counted" state, which uses a sentence that already existed.

NOT MEASURED HERE: an encrypted store, or a store of the field's size. On a plaintext synthetic store of 100,000 articles
of about 3 KB (461 MB), 2,000 of them imported e-mails, the old statement took 258 to 459 ms warm (10 to 16 s on its first
passes on a busy machine) and the new one 5 to 23 ms; the cost of the new one follows the number of imported e-mails.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import event, func, text
from sqlalchemy.orm import sessionmaker

from src.api import ingestion
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine
from tests.js_source_helper import app_js, function_body


def _store(*, web: int, emails: int, attached_every: int = 2):
    """An in-memory store on the app's schema: ``web`` collected articles and ``emails`` imported ones over three sources,
    every ``attached_every``-th e-mail carrying an attach record."""
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, future=True)()
    for i in range(3):
        session.add(Source(name=f"S{i}", domain=f"s{i}.test", enabled=bool(i)))
    session.commit()
    now = datetime.now(UTC)
    rows = []
    for i in range(web + emails):
        mail = i >= web
        via = None
        if mail and (i - web) % attached_every == 0:
            via = "attach-exact:host" if i % 3 else "new-email-source:registrable"
        rows.append({
            "url": f"u{i}", "canonical_url": f"imap:<m{i}@x>" if mail else f"https://s{i % 3}.test/a/{i}",
            "source_id": 1 + i % 3, "title": f"T{i}", "content": f"body {i}", "hash": f"h{i}", "word_count": 2,
            "created_at": now, "updated_at": now, "newsletter_attached_via": via,
        })
    for off in range(0, len(rows), 10_000):
        session.execute(Article.__table__.insert(), rows[off:off + 10_000])
    session.commit()
    return engine, session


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


@pytest.mark.parametrize("analyzed", [False, True])
def test_the_read_searches_the_canonical_url_index_and_never_scans_the_articles(analyzed):
    engine, session = _store(web=3_000, emails=300)
    if analyzed:
        session.execute(text("ANALYZE"))
        session.commit()
    ran = [s for s in _statements(engine, lambda: ingestion._attached_rows(session)) if "newsletter_attached_via" in s[0]]
    assert len(ran) == 1, ran
    statement, parameters = ran[0]
    raw = session.connection().connection.driver_connection
    plan = [r[3] for r in raw.execute("EXPLAIN QUERY PLAN " + statement, parameters)]
    assert plan == ["SEARCH articles USING INDEX idx_article_canonical_url (canonical_url>? AND canonical_url<?)"], plan


def test_the_figures_are_the_ones_the_unbounded_statement_gave():
    _engine, session = _store(web=500, emails=120, attached_every=3)
    old = {
        (int(sid), via): int(n)
        for sid, via, n in session.query(Article.source_id, Article.newsletter_attached_via, func.count(Article.id))
        .filter(Article.newsletter_attached_via.isnot(None))
        .group_by(Article.source_id, Article.newsletter_attached_via)
    }
    assert sum(old.values()) == 40
    assert {(int(sid), via): n for sid, via, n in ingestion._attached_rows(session)} == old
    out = ingestion.newsletter_attach_summary(db=session)
    assert out["counted"] is True and out["attached"] == 40
    assert sorted(g["articles"] for g in out["groups"]) == sorted(old.values())


def test_every_attach_record_the_import_writes_is_inside_the_range_the_read_covers():
    """The range is exact only while the import stores ``imap:`` canonical URLs: a change of that spelling fails here."""
    from src.catalog import publicsuffix
    from src.ingest.email import ingest_emails

    publicsuffix._reset_cache_for_tests()
    try:
        engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine, future=True)()
        session.add(Source(name="BBC", domain="bbc.com", enabled=True))
        bucket = Source(name="Imported newsletters (.eml)", domain="newsletters.import.local", enabled=False,
                        source_type="newsletter")
        session.add(bucket)
        session.commit()

        def _eml(sender: str, mid: str) -> bytes:
            return (
                f"From: Publisher <{sender}>\nSubject: About {mid}\nMessage-ID: <{mid}>\n"
                "Date: Mon, 05 Jan 2026 18:00:00 +0000\nContent-Type: text/plain; charset=utf-8\n\n"
                f"A newsletter body about {mid} with enough ordinary sentences in it that the importer treats it as "
                "real prose rather than an empty shell.\n"
            ).encode()

        ingest_emails(session, bucket, [_eml("news@email.bbc.com", "m1@x"), _eml("hi@other.example", "m2@x")])
        attached = session.query(Article.canonical_url).filter(Article.newsletter_attached_via.isnot(None)).all()
        assert len(attached) == 2, "the import attached nothing, so this test would hold nothing"
        for (canonical,) in attached:
            assert ingestion._EMAIL_CANONICAL_LO <= canonical < ingestion._EMAIL_CANONICAL_HI, canonical
        assert ingestion.newsletter_attach_summary(db=session)["attached"] == 2
    finally:
        publicsuffix._reset_cache_for_tests()


def test_a_read_past_its_deadline_answers_not_counted_and_never_a_zero(monkeypatch):
    """The REAL deadline at a tiny value: the progress handler is asked every 20,000 opcodes, so the range must hold enough
    rows for the loop to reach that (30,000 here)."""
    _engine, session = _store(web=10, emails=30_000, attached_every=1)
    monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "0.000001")
    out = ingestion.newsletter_attach_summary(db=session)
    assert out["counted"] is False and out["attached"] is None and out["groups"] == [], out
    assert out["caveat"] and out["method"], "the caveat travels with the panel whether or not the count was read"
    monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "60")
    assert ingestion.newsletter_attach_summary(db=session)["attached"] == 30_000


def test_a_server_at_its_heavy_read_limit_answers_not_counted(monkeypatch):
    from src.api import heavy

    def _busy(*_a, **_k):
        raise heavy.HeavyBusy("at capacity")

    monkeypatch.setattr(heavy, "run_heavy", _busy)
    _engine, session = _store(web=5, emails=4)
    out = ingestion.newsletter_attach_summary(db=session)
    assert out["counted"] is False and out["attached"] is None


def test_the_page_says_not_counted_before_it_can_hide_the_panel_as_empty():
    body = function_body(app_js(), "loadNewsletterAttach")
    cut = body.index("d.counted === false")
    hide = body.index("!d.attached")
    assert cut < hide, "an uncounted answer (attached: null) reached the branch that hides the panel as if nothing were filed"
    branch = body[cut:hide]
    assert 't("not counted")' in branch and 't("Automatically filed newsletters")' in branch
    assert 'host.style.display = ""' in branch and "return;" in branch
