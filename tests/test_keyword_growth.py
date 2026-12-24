"""Vocabulary-growth curve (src/analytics/keyword_growth.py).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Pins: the cumulative curve is correct + monotonic, the figure is read DECRYPT-FREE
(no Article rows needed — proves it never joins to the encrypted articles table), the
Heaps fit separates a saturating vocabulary from junk-linear growth, undated mentions
are counted not dropped, and there is NO score key anywhere.
"""

from datetime import date

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.analytics.keyword_growth import _fit_heaps, keyword_growth_curve
from src.database.models import Base, Keyword, KeywordMention


def _sess():
    engine = create_engine(
        "sqlite:///:memory:", future=True, connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, future=True)()


def _kw(s, norm):
    k = Keyword(term=norm, normalized_term=norm, language="en", frequency=0)
    s.add(k)
    s.flush()
    return k


def _m(s, kw, art, d, count=1):
    s.add(KeywordMention(keyword_id=kw.id, article_id=art, count=count, observed_on=d))


def _no_score_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert "score" not in k.lower(), f"score key found: {k}"
            _no_score_keys(v)
    elif isinstance(obj, list):
        for x in obj:
            _no_score_keys(x)


def test_curve_is_cumulative_and_decrypt_free():
    s = _sess()
    # NB: NO Article rows are ever created -> the curve must read keyword_mentions only.
    a, b, c = _kw(s, "alpha"), _kw(s, "beta"), _kw(s, "gamma")
    # day 1: alpha (in two articles) + beta -> 2 new keywords, 6 tokens
    _m(s, a, 1, date(2026, 1, 1), 2)
    _m(s, a, 2, date(2026, 1, 1), 1)
    _m(s, b, 1, date(2026, 1, 1), 3)
    # day 2: alpha again (NOT new) + gamma (new) -> +1 keyword, +6 tokens
    _m(s, a, 3, date(2026, 1, 2), 1)
    _m(s, c, 3, date(2026, 1, 2), 5)
    s.commit()

    r = keyword_growth_curve(s)
    assert r["kind"] == "keyword-growth-curve" and r["schema"] == "oo-keyword-growth-1"
    assert r["totals"]["keywords"] == 3
    assert r["totals"]["tokens"] == 12  # 2+1+3 + 1+5
    assert r["totals"]["articles"] == 3  # distinct article ids 1,2,3

    ser = r["series"]
    assert ser[0]["keywords"] == 2 and ser[0]["tokens"] == 6   # end of day 1
    assert ser[-1]["keywords"] == 3 and ser[-1]["tokens"] == 12  # end of day 2
    for i in range(1, len(ser)):  # cumulative -> non-decreasing
        assert ser[i]["keywords"] >= ser[i - 1]["keywords"]
        assert ser[i]["tokens"] >= ser[i - 1]["tokens"]

    _no_score_keys(r)  # no composite score anywhere


def test_undated_mentions_are_counted_not_dropped():
    s = _sess()
    a = _kw(s, "alpha")
    _m(s, a, 1, date(2026, 1, 1), 1)
    _m(s, a, 2, None, 4)  # a mention with no observed_on
    s.commit()
    r = keyword_growth_curve(s)
    assert r["totals"]["undated_mentions"] == 1
    assert r["totals"]["tokens"] == 1  # the undated 4 tokens are excluded from the curve
    assert "1 mentions have no date" in r["caveat"]


def test_heaps_fit_separates_saturating_from_junk():
    # A saturating vocabulary: tokens grow 1000x while new keywords slow down -> beta < 1.
    sat = _fit_heaps([10, 100, 1000, 10000], [10, 30, 60, 100])
    assert sat["beta"] is not None and 0.0 < sat["beta"] < 1.0
    # Junk: every new word is a brand-new keyword -> near-linear, beta ~ 1.
    junk = _fit_heaps([10, 100, 1000, 10000], [10, 100, 1000, 10000])
    assert junk["beta"] is not None and 0.9 < junk["beta"] <= 1.05
    # Too few points -> honest None, never a fabricated slope.
    assert _fit_heaps([1], [1])["beta"] is None


def test_empty_corpus_is_honest():
    s = _sess()
    r = keyword_growth_curve(s)
    assert r["totals"]["keywords"] == 0 and r["series"] == []
    assert r["heaps"]["beta"] is None  # no fabricated curve on no data


def _slow_curve(monkeypatch, started, let_go):
    """Put a curve that waits for ``let_go`` in the real one's place, and count its runs."""
    import src.analytics.keyword_growth as kg

    runs: list[int] = []

    def curve(_db):
        runs.append(1)
        started.set()
        assert let_go.wait(10)
        return {"kind": "keyword-growth-curve"}

    monkeypatch.setattr(kg, "keyword_growth_curve", curve)
    return runs


def test_a_second_press_shares_the_running_read(monkeypatch):
    """Row 1535: one scan of every mention, however many windows ask for it at once."""
    import threading

    import src.api.heavy as heavy
    from src.api.diagnostics.corpus import keyword_growth

    started, let_go = threading.Event(), threading.Event()
    runs = _slow_curve(monkeypatch, started, let_go)
    follower_waits = threading.Event()
    patience = heavy._follower_wait_s

    def waiting():
        follower_waits.set()
        return patience()

    monkeypatch.setattr(heavy, "_follower_wait_s", waiting)
    first = _sess()
    each_its_own = (first, sessionmaker(bind=first.get_bind(), future=True)())  # as two requests have
    got: list = []
    threads = [
        threading.Thread(target=lambda db=db: got.append(keyword_growth(download=False, db=db).status_code), daemon=True)
        for db in each_its_own
    ]
    threads[0].start()
    assert started.wait(10)
    threads[1].start()
    assert follower_waits.wait(10)
    let_go.set()
    for t in threads:
        t.join(10)
    assert got == [200, 200] and len(runs) == 1


def test_the_button_s_read_ends_by_itself_and_the_bundle_keeps_its_own_deadline(monkeypatch):
    import src.analytics.keyword_growth as kg
    from src.api import heavy
    from src.api.diagnostics import corpus
    from src.database.maintenance import deadline_left_s, statement_deadline

    left: list[float] = []

    def curve(db):
        left.append(deadline_left_s(db))
        return {"kind": "keyword-growth-curve"}

    monkeypatch.setattr(kg, "keyword_growth_curve", curve)
    s = _sess()
    corpus.keyword_growth(download=False, db=s)
    assert 0 < left[0] <= corpus.KEYWORD_GROWTH_DEADLINE_S and left[0] > corpus.KEYWORD_GROWTH_DEADLINE_S - 30

    def never(*_a, **_k):
        raise AssertionError("the bundle's member went through the shared read: it could be refused as busy")

    monkeypatch.setattr(heavy, "guarded_read", never)
    with statement_deadline(s, 7.0):
        corpus.keyword_growth(download=False, db=s)
    assert 0 < left[1] <= 7.0
