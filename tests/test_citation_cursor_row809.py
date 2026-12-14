"""Row 809: the per-pass citation discovery walks the whole link table, and proposes host names only.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Field diagnostics: the citation scan read ``DISTINCT normalized_url, article_id`` in the database's own order under a
30 s budget with no cursor, so on a large store every pass read the same first slice (tens of thousands of rows of
millions) and proposed the same alphabetically-first domains; and the host normaliser let through strings that are no
host (a single word, a stray ``%20https``, a comma in the name, an IP address).

Pinned here, with a fake clock (never real timing): a pass cut short by its budget stores where it stopped, the next
pass goes on from there and wraps to the first article at the end, a full pass from a cursor reads every row and says
it is complete; and :func:`host_name` keeps host names and refuses the rest. Synthetic names; no network.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from src.catalog.normalize import host_name, registrable_domain
from src.database.models import Article, ArticleLink, Base, DerivedMeta, Source
from tests._app_engine import app_sqlite_engine

# --------------------------------------------------------------------------- the host check


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("news-site.org", "news-site.org"),
        ("https://www.News-Site.ORG:8443/a/b?c=1", "news-site.org"),  # www., port and case go as registrable_domain drops them
        ("https://user@sub.news-site.co.uk/x", "sub.news-site.co.uk"),
        ("http://news-site.org./x", "news-site.org"),  # a trailing dot is the same host
        ("https://bücher-blatt.de/x", "bücher-blatt.de"),  # a Unicode name, checked in punycode, returned as given
        ("xn--bcher-blatt-xob.de", "xn--bcher-blatt-xob.de"),
        ("https://site.xn--p1ai/x", "site.xn--p1ai"),  # an internationalised top-level label
    ],
)
def test_a_host_name_is_kept(given, expected):
    assert host_name(given) == expected


@pytest.mark.parametrize(
    "given",
    [
        None, "", "   ",
        "http", "send", "municipalidad",  # one word, no dot
        "%20https", "https://%20https://news-site.org/x",  # a stray encoded scheme where the host stands
        "news,site", "news-site,org", "www;news-site", "two words.org",  # characters no host name has
        "192.0.2.7", "http://192.0.2.7/x", "http://192.0.2.7:8080/x", "127.1", "0x7f.1",  # IPv4 and numeric shorthands
        "[2001:db8::1]", "http://[2001:db8::1]:8080/x",  # IPv6 literals
        "news-site.123", "-bad.org", "bad-.org", "a..org", ("x" * 64) + ".org", ("a." * 127) + "org",
    ],
)
def test_a_string_that_is_no_host_is_refused(given):
    assert host_name(given) is None


def test_the_dedup_normaliser_itself_is_unchanged():
    """Link analysis and the laundering check key on registrable_domain; only discovery asks for a host name."""
    assert registrable_domain("http") == "http"
    assert registrable_domain("http://192.0.2.7/x") == "192.0.2.7"


# --------------------------------------------------------------------------- the cursor


@pytest.fixture()
def db():
    engine = app_sqlite_engine(":memory:")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()
    engine.dispose()


def _seed(s, n: int) -> list[str]:
    """``n`` articles, the i-th citing its own domain once; returns the domains in article order."""
    tag = uuid.uuid4().hex[:8]
    src = Source(name=f"S {tag}", domain=f"s-{tag}.org", language="en")
    s.add(src)
    s.flush()
    doms = []
    for i in range(n):
        a = Article(
            url=f"https://s-{tag}.org/{i}", canonical_url=f"https://s-{tag}.org/{i}", source_id=src.id,
            title=f"Item {i}", content="x " * 50, language="en", hash=uuid.uuid4().hex + uuid.uuid4().hex,
        )
        s.add(a)
        s.flush()
        # Named so that the alphabetical order is the REVERSE of the article order: a scan in url order would read the
        # last article's link first.
        dom = f"{chr(ord('z') - i)}-cited-{tag}.org"
        s.add(ArticleLink(article_id=a.id, url=f"https://{dom}/p", normalized_url=f"https://{dom}/p", link_type="external"))
        doms.append(dom)
    s.commit()
    return doms


def _clock(monkeypatch, rows_within_budget: int):
    """Call 1 sets the deadline; the next ``rows_within_budget`` row checks are within it; the one after is past it,
    so a pass reads ``rows_within_budget + 1`` rows.

    Row 1012 (the R351 shape): ``citation_candidates`` imports ``time`` inside the function, so the patch is on the
    process-wide ``time.monotonic``. Only calls from THIS test's thread are counted and faked; any other thread in the
    worker (a job, a pool, a timer) gets the real clock, so it can neither use up the counted calls nor read a fake time.
    """
    import threading
    import time

    real = time.monotonic
    mine = threading.get_ident()
    calls = {"n": 0}

    def fake():
        if threading.get_ident() != mine:
            return real()
        calls["n"] += 1
        return 0.0 if calls["n"] <= rows_within_budget + 1 else 1_000_000.0

    monkeypatch.setattr("time.monotonic", fake)
    return calls


def _pass(s, monkeypatch, rows_within_budget: int | None) -> dict:
    from src.discovery.channels import citation_candidates, citation_channel

    if rows_within_budget is None:
        monkeypatch.undo()
        result = citation_candidates(s, cap=100, min_citations=1, budget_s=0)  # unbounded
    else:
        _clock(monkeypatch, rows_within_budget)
        result = citation_candidates(s, cap=100, min_citations=1, budget_s=1.0)
        monkeypatch.undo()
    citation_channel(s, cap=100, min_citations=1, _decided=result)
    s.commit()
    return result


def _proposed(result) -> list[str]:
    return [d["domain"] for d in result["decisions"]]


def test_passes_cut_short_by_the_budget_go_on_where_the_last_one_stopped_and_wrap(db, monkeypatch):
    from src.discovery.channels import CITATION_CURSOR_KEY, citation_scan_cursor

    doms = _seed(db, 6)
    ids = [aid for (aid,) in db.query(Article.id).order_by(Article.id)]
    assert citation_scan_cursor(db) == 0

    first = _pass(db, monkeypatch, 2)  # reads articles 1-3; 1-2 in full
    assert first["complete"] is False and first["rows_scanned"] == 3
    assert sorted(_proposed(first)) == sorted(doms[:3])
    assert citation_scan_cursor(db) == ids[1]
    assert db.get(DerivedMeta, CITATION_CURSOR_KEY).value == str(ids[1])

    second = _pass(db, monkeypatch, 2)  # starts at article 3, reads 3-5
    assert second["rows_scanned"] == 3
    assert sorted(_proposed(second)) == sorted(doms[3:5])  # article 3's domain was proposed already
    assert citation_scan_cursor(db) == ids[3]

    third = _pass(db, monkeypatch, 2)  # article 5, 6, then wraps to article 1
    assert third["rows_scanned"] == 3
    assert _proposed(third) == [doms[5]]
    assert citation_scan_cursor(db) == ids[5]

    # Every domain was reached in three passes, none of them the whole table.
    assert {d for (d,) in db.execute(text("SELECT domain FROM source_candidates"))} == set(doms)


def test_a_full_pass_from_a_cursor_reads_every_row_and_says_it_is_complete(db, monkeypatch):
    from src.discovery.channels import citation_scan_cursor

    doms = _seed(db, 5)
    _pass(db, monkeypatch, 1)  # leaves a cursor part way
    start = citation_scan_cursor(db)
    assert start > 0
    full = _pass(db, monkeypatch, None)
    assert full["complete"] is True and full["reason"] is None
    assert full["rows_scanned"] == len(doms)  # the rows after the cursor and the rows before it, once each
    assert citation_scan_cursor(db) == start
    for d in full["decisions"]:
        assert "distinct_citing_articles" in d["evidence"]


def test_an_unreadable_cursor_starts_from_the_first_article(db):
    from src.discovery.channels import CITATION_CURSOR_KEY, citation_scan_cursor

    db.add(DerivedMeta(key=CITATION_CURSOR_KEY, value="not a number"))
    db.commit()
    assert citation_scan_cursor(db) == 0


def test_the_scan_proposes_no_string_that_is_no_host(db):
    from src.discovery.channels import citation_candidates

    tag = uuid.uuid4().hex[:8]
    src = Source(name=f"S {tag}", domain=f"s-{tag}.org", language="en")
    db.add(src)
    db.flush()
    bad = ["https://send/x", "https://%20https/x", "http://192.0.2.7/x", "https://news,site/x"]
    for i in range(3):
        a = Article(
            url=f"https://s-{tag}.org/{i}", canonical_url=f"https://s-{tag}.org/{i}", source_id=src.id, title=f"I {i}",
            content="x " * 50, language="en", hash=uuid.uuid4().hex + uuid.uuid4().hex,
        )
        db.add(a)
        db.flush()
        for u in [*bad, f"https://good-{tag}.org/{i}"]:
            db.add(ArticleLink(article_id=a.id, url=u, normalized_url=u, link_type="external"))
    db.commit()
    assert _proposed(citation_candidates(db, cap=100, min_citations=3, budget_s=0)) == [f"good-{tag}.org"]


def test_a_rolled_back_apply_keeps_the_old_cursor(db, monkeypatch):
    from src.discovery.channels import citation_candidates, citation_channel, citation_scan_cursor

    _seed(db, 6)
    _pass(db, monkeypatch, 1)
    before = citation_scan_cursor(db)
    assert before > 0
    _clock(monkeypatch, 1)
    result = citation_candidates(db, cap=100, min_citations=1, budget_s=1.0)
    monkeypatch.undo()
    assert result["next_cursor"] != before
    with db.begin_nested() as sp:  # the apply step as run_discovery runs it, then a failure rolls its savepoint back
        citation_channel(db, cap=100, min_citations=1, _decided=result)
        sp.rollback()
    db.commit()
    assert citation_scan_cursor(db) == before


def test_a_cursor_above_every_article_wraps_and_reads_everything(db, monkeypatch):
    from src.discovery.channels import CITATION_CURSOR_KEY, citation_scan_cursor

    doms = _seed(db, 4)
    top = max(aid for (aid,) in db.query(Article.id))
    db.add(DerivedMeta(key=CITATION_CURSOR_KEY, value=str(top + 1000)))  # e.g. articles removed since
    db.commit()
    full = _pass(db, monkeypatch, None)
    assert full["complete"] is True and full["rows_scanned"] == len(doms)
    assert sorted(_proposed(full)) == sorted(doms)
    assert citation_scan_cursor(db) == top + 1000


def _seed_long_first_article(s, links: int) -> list[int]:
    """Two articles; the first has ``links`` links, the second one."""
    tag = uuid.uuid4().hex[:8]
    src = Source(name=f"S {tag}", domain=f"s-{tag}.org", language="en")
    s.add(src)
    s.flush()
    ids = []
    for i, n in enumerate((links, 1)):
        a = Article(
            url=f"https://s-{tag}.org/{i}", canonical_url=f"https://s-{tag}.org/{i}", source_id=src.id, title=f"I {i}",
            content="x " * 50, language="en", hash=uuid.uuid4().hex + uuid.uuid4().hex,
        )
        s.add(a)
        s.flush()
        for j in range(n):
            u = f"https://c{j}-{i}-{tag}.org/p"
            s.add(ArticleLink(article_id=a.id, url=u, normalized_url=u, link_type="external"))
        ids.append(a.id)
    s.commit()
    return ids


def test_an_article_cut_short_is_read_again_once_then_stepped_past(db, monkeypatch):
    from src.discovery.channels import citation_scan_cursor

    first, _second = _seed_long_first_article(db, 5)
    one = _pass(db, monkeypatch, 1)  # reads 2 of the first article's 5 links
    assert one["complete"] is False and one["cut_short"] == first
    assert citation_scan_cursor(db) == 0  # not past a partly read article: the next pass reads it again
    two = _pass(db, monkeypatch, 1)  # cut short on the same article a second time
    assert two["cut_short"] is None
    assert citation_scan_cursor(db) == first  # stepped past it: the scan cannot stall on it for ever


def test_another_thread_neither_uses_up_the_fake_clock_nor_reads_it(monkeypatch):
    """Row 1012: run 48611321287 failed `assert 1 == 3` when another thread in the worker used up the counted calls."""
    import threading
    import time

    calls = _clock(monkeypatch, rows_within_budget=2)
    seen: list[float] = []
    t = threading.Thread(target=lambda: seen.extend(time.monotonic() for _ in range(50)))
    t.start()
    t.join()
    assert calls["n"] == 0 and all(0.0 < v < 1_000_000.0 for v in seen)
    assert [time.monotonic() for _ in range(4)] == [0.0, 0.0, 0.0, 1_000_000.0]
