"""R101: a quarantined article leaves every keyword figure, the language series and the equilibrium lever.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The ruling (2026-09-30, the question ``D22`` / ``PRH-06``) asks for ONE slice: the incremental counters (with deltas
when an article is stamped AND when it is un-stamped), the rollup and columnar read side and their live fallbacks
(so one call never answers differently depending on which served it), the per-language series and the lever that
must move with it, and the effect on ``furniture_share`` measured first.

Each test below reproduces the gap on the code before the slice: the corpus is three articles that mention the
same word, and one of them is stamped. Before R101 every served count still said three.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.analytics import queries as q
from src.analytics.extract import BaselineExtractor
from src.analytics.store import (
    backfill_keyword_counters,
    index_article,
    reconcile_keyword_counters,
    shift_keyword_counters_for_quarantine,
)
from src.database.derived_views import ensure_derived_views
from src.database.models import Article, Base, Keyword, KeywordMention, Source
from tests._app_engine import app_sqlite_engine

WORD = "zanzibarite"
BODY = (
    f"The {WORD} survey found {WORD} deposits near the coast. Officials said the {WORD} "
    "find would be studied by a team of geologists over the coming months."
)


@pytest.fixture()
def db(monkeypatch):
    monkeypatch.setenv("OO_COLUMNAR_SERVE", "0")  # the live path; the rollup has its own tests below
    engine = app_sqlite_engine(
        ":memory:", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    ensure_derived_views(engine)
    s = sessionmaker(bind=engine, future=True)()
    s.add(Source(name="S", domain="x.test", country="fr", language="en"))
    s.commit()
    yield s
    s.close()


def _add(db, n: int, *, language: str = "en", when: datetime | None = None, quarantined: bool = False) -> Article:
    when = when or datetime.now(UTC) - timedelta(days=1)
    a = Article(
        url=f"https://x.test/news/{n}",
        canonical_url=f"https://x.test/news/{n}",
        source_id=1,
        title=f"Story {n}",
        content=BODY,
        hash=f"h{n}",
        country="fr",
        language=language,
        published_at=when,
        created_at=when,
        quarantined=quarantined or None,
    )
    db.add(a)
    db.commit()
    return a


def _corpus(db) -> list[Article]:
    arts = [_add(db, n) for n in range(3)]
    for a in arts:
        index_article(db, a, extractor=BaselineExtractor())
    return arts


def _stamp(db, article: Article) -> None:
    """Stamp one article the way the quarantine job does: the stamp and the counter shift in one transaction."""
    db.query(Article).filter(Article.id == article.id).update({"quarantined": True}, synchronize_session=False)
    shift_keyword_counters_for_quarantine(db, [article.id], quarantined=True)
    db.commit()


def _unstamp(db, article: Article) -> None:
    db.query(Article).filter(Article.id == article.id).update({"quarantined": False}, synchronize_session=False)
    shift_keyword_counters_for_quarantine(db, [article.id], quarantined=False)
    db.commit()


def _kw(db) -> Keyword:
    db.expire_all()
    kw = db.query(Keyword).filter(Keyword.normalized_term == WORD).one()
    return kw


def _live_unquarantined(db, kid: int) -> tuple[int, int]:
    """The counters' truth under R101: the GROUP BY over mentions of articles that are not quarantined."""
    m, a = (
        db.query(func.sum(KeywordMention.count), func.count(func.distinct(KeywordMention.article_id)))
        .join(Article, Article.id == KeywordMention.article_id)
        .filter(KeywordMention.keyword_id == kid, Article.quarantined.isnot(True))
        .one()
    )
    return int(m or 0), int(a or 0)


def _row(result: dict) -> dict:
    return next(t for t in result["terms"] if t["normalized"] == WORD)


# --------------------------------------------------------------------------- counters


def test_stamping_an_article_takes_its_mentions_out_of_the_counters(db):
    arts = _corpus(db)
    kw = _kw(db)
    before = (kw.mention_count, kw.article_count)
    assert before[1] == 3
    _stamp(db, arts[0])
    kw = _kw(db)
    assert kw.article_count == 2
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)
    assert kw.mention_count == before[0] - before[0] // 3


def test_unstamping_puts_them_back_exactly(db):
    arts = _corpus(db)
    before = (_kw(db).mention_count, _kw(db).article_count)
    _stamp(db, arts[1])
    _unstamp(db, arts[1])
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == before


def test_reindexing_a_quarantined_article_moves_no_counter(db):
    arts = _corpus(db)
    _stamp(db, arts[2])
    after_stamp = (_kw(db).mention_count, _kw(db).article_count)
    index_article(db, db.get(Article, arts[2].id), extractor=BaselineExtractor())
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == after_stamp == _live_unquarantined(db, kw.id)
    # Its mention rows are still there: quarantine is reversible, so the rows stay.
    assert db.query(KeywordMention).filter(KeywordMention.article_id == arts[2].id).count() > 0


def test_an_article_stored_already_quarantined_never_enters_the_counters(db):
    _corpus(db)
    a = _add(db, 9, quarantined=True)
    index_article(db, a, extractor=BaselineExtractor())
    kw = _kw(db)
    assert kw.article_count == 3
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)


@pytest.mark.parametrize("repair", ["reconcile", "backfill"])
def test_the_authoritative_repairs_leave_quarantined_articles_out_too(db, repair):
    """Otherwise the next reconcile would put back what the stamp took out, and report it as drift repaired."""
    arts = _corpus(db)
    _stamp(db, arts[0])
    want = (_kw(db).mention_count, _kw(db).article_count)
    if repair == "reconcile":
        out = reconcile_keyword_counters(db, budget_s=0)
        assert out["drift_repaired"] == 0
    else:
        backfill_keyword_counters(db)
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == want


def test_the_quarantine_job_write_path_moves_the_counters_and_bumps_the_epoch(db):
    """The real stamp path: a thin homepage body is a ``url_homepage`` candidate."""
    from src.analytics.corpus_epoch import get_corpus_epoch
    from src.analytics.quarantine_job import default_quarantine_candidates_batch

    _corpus(db)
    junk = Article(
        url="https://x.test/", canonical_url="https://x.test/", source_id=1, title="Home",
        content=f"{WORD} {WORD} menu", hash="junk", country="fr", language="en", word_count=3,
        published_at=datetime.now(UTC) - timedelta(days=1), created_at=datetime.now(UTC) - timedelta(days=1),
    )
    db.add(junk)
    db.commit()
    index_article(db, junk, extractor=BaselineExtractor())
    with_junk = _kw(db).article_count
    epoch0 = get_corpus_epoch(db)

    out = default_quarantine_candidates_batch(db, article_ids=[junk.id], write=True)
    assert out["newly_written"] == 1, out
    kw = _kw(db)
    assert kw.article_count == with_junk - 1
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)
    assert get_corpus_epoch(db) == epoch0 + 1  # the rollup's change gate cannot see a stamp otherwise

    # Idempotent: a second run over the same article stamps nothing and subtracts nothing.
    again = default_quarantine_candidates_batch(db, article_ids=[junk.id], write=True)
    assert again["newly_written"] == 0
    assert _kw(db).article_count == with_junk - 1
    assert get_corpus_epoch(db) == epoch0 + 1


def test_a_stamp_another_path_landed_first_is_not_subtracted_twice(db, monkeypatch):
    """``to_write`` is read before the write gate; an import's screening may stamp the same article in between. Only
    the UPDATE that really changes the row may move the counters."""
    from src.analytics.quarantine_job import default_quarantine_candidates_batch
    from src.database import writer

    _corpus(db)
    junk = Article(
        url="https://x.test/", canonical_url="https://x.test/", source_id=1, title="Home",
        content=f"{WORD} {WORD} menu", hash="junk2", country="fr", language="en", word_count=3,
        published_at=datetime.now(UTC) - timedelta(days=1), created_at=datetime.now(UTC) - timedelta(days=1),
    )
    db.add(junk)
    db.commit()
    index_article(db, junk, extractor=BaselineExtractor())
    before = _kw(db).article_count

    real = writer.connection_first
    raced = []

    def other_path_first(session):
        if not raced:  # the other stamping path finishes between the read and the gate
            raced.append(1)
            _stamp(session, junk)
        return real(session)

    monkeypatch.setattr(writer, "connection_first", other_path_first)
    out = default_quarantine_candidates_batch(db, article_ids=[junk.id], write=True)
    assert raced and out["newly_written"] == 0
    kw = _kw(db)
    assert kw.article_count == before - 1, "subtracted once, by the path that stamped it"
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)


# --------------------------------------------------------------------------- served counts (live)


def test_top_terms_corpus_wide_and_windowed_agree_and_leave_it_out(db):
    arts = _corpus(db)
    _stamp(db, arts[0])
    wide = _row(q.top_terms(db, limit=50))
    windowed = _row(q.top_terms(db, days=30, limit=50))
    per_country = _row(q.top_terms(db, days=30, country="fr", limit=50))
    closed = _row(q.top_terms(db, days=30, end=date.today() + timedelta(days=1), limit=50))
    assert wide["articles"] == windowed["articles"] == per_country["articles"] == closed["articles"] == 2
    assert wide["mentions"] == windowed["mentions"] == per_country["mentions"] == closed["mentions"]


def test_trend_bars_leave_it_out_and_the_brush_still_names_it(db):
    arts = _corpus(db)
    full = q.trend(db, WORD, bucket="day")
    _stamp(db, arts[0])
    t = q.trend(db, WORD, bucket="day")
    assert t["articles"] == 2
    assert t["total"] == full["total"] - full["total"] // 3
    lo = date.today() - timedelta(days=30)
    brush = q.trend_range_article_ids(db, WORD, start=lo, end=date.today(), bucket="day")
    assert brush["articles"] == 2
    assert brush["mentions"] == t["total"]  # the selection's total is the bars' own total
    assert brush["quarantined_excluded"] == 1  # the population the bars no longer count, stated


def test_trending_live_counts_leave_it_out(db, monkeypatch):
    """``trending``'s live window sums go through ``windowed_group_counts`` with the shared filter."""
    from src.database import query as dbq

    seen: list[tuple] = []
    real = dbq.windowed_group_counts

    def spy(session, **kw):
        out = real(session, **kw)
        seen.append(out)
        return out

    monkeypatch.setattr(dbq, "windowed_group_counts", spy)
    arts = _corpus(db)
    _stamp(db, arts[0])
    q.trending(db, window_days=7, baseline_days=7, min_recent=1)
    kid = _kw(db).id
    recent = [kept for kept, _groups in seen if kid in kept]
    assert recent, "the live window was never read"
    assert recent[0][kid] == _kw(db).mention_count  # the window sum equals the (filtered) counter


def test_supergroup_live_fallbacks_leave_it_out(db):
    from src.analytics import supergroup_rising, supergroup_stats

    arts = _corpus(db)
    _stamp(db, arts[0])
    kw = _kw(db)
    lo, hi = date.today() - timedelta(days=30), date.today() + timedelta(days=1)
    assert supergroup_stats._per_id_mentions(db, [kw.id])[kw.id] == kw.mention_count
    assert supergroup_stats._windowed_sum(db, [kw.id], lo, hi) == kw.mention_count
    total = db.query(func.sum(Keyword.mention_count)).scalar()
    assert supergroup_rising._corpus_volume(db, lo, hi) == total
    assert sum(p["count"] for p in supergroup_stats.daily_series(db, [kw.id], days=30)) == kw.mention_count


# --------------------------------------------------------------------------- the rollup and the day counts
# The DuckDB rollup's build, tail and parity are pinned in tests/test_rollup_parity_bound.py (a duckdb file a blocking CI job runs).


def test_the_day_counts_table_leaves_it_out_built_and_on_a_stale_day(tmp_path):
    """``trending``'s second store: the per-day table and the stale days it reads live (R623, R625)."""
    from tests.test_day_counts import HI, LO, _build, _corpus, _put_epoch_back, _served

    eng, s, ex = _corpus(tmp_path)
    arts = s.query(Article).order_by(Article.id).all()
    s.query(Article).filter(Article.id == arts[0].id).update({"quarantined": True}, synchronize_session=False)
    s.commit()
    _build(eng)

    def live_unquarantined():
        return {
            int(k): int(v)
            for k, v in s.query(KeywordMention.keyword_id, func.sum(KeywordMention.count))
            .join(Article, Article.id == KeywordMention.article_id)
            .filter(KeywordMention.observed_on >= LO, KeywordMention.observed_on <= HI, Article.quarantined.isnot(True))
            .group_by(KeywordMention.keyword_id)
        }

    assert _served(s) == live_unquarantined()

    # A day made stale (a new article lands on it: the tail) is read live, and its quarantined rows stay out there too.
    from tests.test_day_counts import _add

    late = _add(s, ex, 50, 2)
    s.query(Article).filter(Article.id == late.id).update({"quarantined": True}, synchronize_session=False)
    s.commit()
    _put_epoch_back(s, eng)
    assert _served(s) == live_unquarantined()


# --------------------------------------------------------------------------- language series and the lever


def test_the_language_series_and_the_lever_leave_it_out_together(db):
    from src.database.snapshots import article_counts_by_language
    from src.scheduler.equilibrium import corpus_language_shares

    now = datetime.now(UTC)
    for n in range(3):
        _add(db, 100 + n, language="en", when=now - timedelta(hours=2))
    junk = [_add(db, 200 + n, language="de", when=now - timedelta(hours=2)) for n in range(3)]
    for a in junk:
        db.query(Article).filter(Article.id == a.id).update({"quarantined": True}, synchronize_session=False)
    db.commit()

    shares = corpus_language_shares(db)
    assert shares == {"en": 1.0}
    series = article_counts_by_language(db, days=2, now=now)
    langs = {s["language"]: s["total"] for s in series["series"]}
    assert langs == {"en": 3}


# --------------------------------------------------------------------------- measured first: furniture_share


def test_furniture_share_does_not_move(db):
    """R101 asked for the effect on ``furniture_share`` (it feeds the qualification gate) to be measured first.
    It cannot move: the qualification path already drops quarantined ids before it reads any keyword, and it reads
    per-article mention rows, never the counters or the rollup this slice changes. Pinned so a later change that
    makes it read them has to look here."""
    import inspect

    from src.analytics import source_quality

    src = inspect.getsource(source_quality)
    assert "quarantined_excluded" in src and "Article.quarantined.isnot(True)" in src
    assert "Keyword.article_count" not in src and "Keyword.mention_count" not in src
    assert "rollup_serve" not in src and "columnar" not in src


def test_a_keyword_fold_moves_a_quarantined_articles_rows_but_not_the_counters(tmp_path, monkeypatch):
    """The fold (``src/analytics/keyword_fold.py``) moves every mention row of a folded keyword and moved the
    counters for each one, so it put a quarantined article's mentions back into them. Built on
    ``tests/test_keyword_fold.py``'s corpus and job helpers."""
    import tests.test_keyword_fold as kf

    eng, s = kf._corpus(tmp_path, "old.db", lemma=False, monkeypatch=monkeypatch)
    aid = s.execute(text("SELECT id FROM articles WHERE hash = 'en1'")).scalar()
    s.query(Article).filter(Article.id == aid).update({"quarantined": True}, synchronize_session=False)
    shift_keyword_counters_for_quarantine(s, [aid], quarantined=True)
    s.commit()
    kf._run_fold(tmp_path, eng, monkeypatch)
    s.expire_all()
    live = {
        int(k): (int(m), int(n))
        for k, m, n in s.execute(text(
            "SELECT keyword_id, SUM(count), COUNT(*) FROM keyword_mentions"
            " WHERE article_id NOT IN (SELECT id FROM articles WHERE quarantined IS 1) GROUP BY keyword_id"
        ))
    }
    bad = [
        (int(kid), (int(mc or 0), int(ac or 0)), live.get(int(kid), (0, 0)))
        for kid, mc, ac in s.execute(text("SELECT id, mention_count, article_count FROM keywords"))
        if (int(mc or 0), int(ac or 0)) != live.get(int(kid), (0, 0))
    ]
    assert not bad, bad
    assert s.execute(text("SELECT COUNT(*) FROM keyword_mentions WHERE article_id = :a"), {"a": aid}).scalar() > 0


def _old_store(db) -> list[Article]:
    """The pre-R101 state: an article stamped by the old job, its mentions still in the counters."""
    arts = _corpus(db)
    db.query(Article).filter(Article.id == arts[0].id).update({"quarantined": True}, synchronize_session=False)
    db.commit()
    assert _kw(db).article_count == 3, "the fixture must start as an old store does, still counting it"
    return arts


def test_the_upgrade_marks_the_counters_estimated_at_open_and_recomputes_them_in_the_upkeep(db):
    """init_db's half bumps the epoch and writes R101's pending row (fast), so the counters say estimated; the
    upkeep's half recomputes them and removes the row in one commit with the done marker. Neither repeats, and
    neither touches the re-index drain's shared deferral marker."""
    from src.analytics.corpus_epoch import get_corpus_epoch
    from src.analytics.counter_deferral import is_deferral_open
    from src.analytics.quarantine_transition import (
        R101_PENDING_KEY,
        R101_TRANSITION_KEY,
        heal_r101_transition,
        prepare_r101_transition,
    )
    from src.analytics.store import counter_envelope
    from src.database.models import DerivedMeta

    _old_store(db)
    epoch = get_corpus_epoch(db)
    engine = db.get_bind()

    assert prepare_r101_transition(engine) == {"owed": True}
    db.expire_all()
    assert get_corpus_epoch(db) == epoch + 1
    env = counter_envelope(db)
    assert not env.is_exact(), "the stale counters say estimated"
    assert "upgrade recompute is owed" in env.to_dict()["method"]
    assert not is_deferral_open(db), "R101 never borrows the drain's shared marker"
    assert _kw(db).article_count == 3, "nothing recomputed while the store opens"
    assert prepare_r101_transition(engine) == {"owed": True}
    db.expire_all()
    assert db.get(DerivedMeta, R101_PENDING_KEY) is not None

    assert heal_r101_transition(engine)["keywords"] >= 1
    db.expire_all()
    kw = _kw(db)
    assert kw.article_count == 2
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)
    assert db.get(DerivedMeta, R101_TRANSITION_KEY) is not None
    assert db.get(DerivedMeta, R101_PENDING_KEY) is None
    assert "upgrade recompute" not in counter_envelope(db).to_dict()["method"]

    epoch = get_corpus_epoch(db)
    assert prepare_r101_transition(engine) == {"skipped": "done"}
    assert heal_r101_transition(engine) == {"skipped": "done"}
    db.expire_all()
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)
    assert get_corpus_epoch(db) == epoch


def test_the_recompute_leaves_open_a_deferral_it_did_not_open(db):
    from src.analytics.counter_deferral import is_deferral_open, open_deferral
    from src.analytics.quarantine_transition import heal_r101_transition, prepare_r101_transition

    _old_store(db)
    open_deferral(db, reason="a re-index drain")
    prepare_r101_transition(db.get_bind())
    heal_r101_transition(db.get_bind())
    db.expire_all()
    assert is_deferral_open(db), "only the drain's own complete reconcile may close its deferral"


def test_init_db_runs_the_fast_half_and_the_upkeep_the_recompute():
    """The recompute must not hold the store closed: init_db only bumps and marks, the upkeep (after the store is
    queryable on the unlock path) recomputes."""
    import inspect

    from src.api import main
    from src.database import session as sess

    src = inspect.getsource(sess.init_db)
    assert "prepare_r101_transition(engine)" in src and "heal_r101_transition" not in src
    assert src.index("prepare_r101_transition(engine)") < src.index("align_stamp_to_head(engine)")
    assert "heal_r101_transition(" in inspect.getsource(main._run_startup_upkeep)


def test_the_keyword_hover_stats_leave_a_quarantined_article_out(db):
    arts = _corpus(db)
    _stamp(db, arts[0])
    kw = _kw(db)
    stats = q.keyword_stats(db, WORD)
    assert (stats["mentions"], stats["articles"]) == _live_unquarantined(db, kw.id) == (kw.mention_count, kw.article_count)


def test_the_vocabulary_growth_curve_leaves_a_quarantined_article_out(db):
    from src.analytics.keyword_growth import keyword_growth_curve

    arts = _corpus(db)
    before = keyword_growth_curve(db)["totals"]
    _stamp(db, arts[0])
    after = keyword_growth_curve(db)["totals"]
    assert after["articles"] == before["articles"] - 1
    assert after["tokens"] < before["tokens"]


def test_the_upgrade_on_a_store_with_no_quarantined_article_only_writes_its_marker(db):
    from src.analytics.corpus_epoch import get_corpus_epoch
    from src.analytics.counter_deferral import is_deferral_open
    from src.analytics.quarantine_transition import (
        R101_TRANSITION_KEY,
        heal_r101_transition,
        prepare_r101_transition,
    )
    from src.database.models import DerivedMeta

    _corpus(db)
    before = (_kw(db).mention_count, _kw(db).article_count)
    epoch = get_corpus_epoch(db)
    assert prepare_r101_transition(db.get_bind()) == {"owed": False}
    assert heal_r101_transition(db.get_bind()) == {"skipped": "done"}
    db.expire_all()
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == before
    assert get_corpus_epoch(db) == epoch, "nothing to rebuild: the stores already agree"
    assert db.get(DerivedMeta, R101_TRANSITION_KEY) is not None
    assert not is_deferral_open(db)


def test_a_failed_recompute_keeps_the_counters_estimated_and_the_next_start_finishes_it(db, monkeypatch):
    from src.analytics.counter_deferral import is_deferral_open
    from src.analytics.quarantine_transition import (
        R101_TRANSITION_KEY,
        heal_r101_transition,
        prepare_r101_transition,
    )
    from src.analytics.store import counter_envelope
    from src.database.models import DerivedMeta

    _old_store(db)
    before = (_kw(db).mention_count, _kw(db).article_count)
    prepare_r101_transition(db.get_bind())
    _fail_the_heal_once(db, monkeypatch)
    db.expire_all()
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == before
    assert db.get(DerivedMeta, R101_TRANSITION_KEY) is None
    assert not counter_envelope(db).is_exact(), "still estimated"

    prepare_r101_transition(db.get_bind())  # the next start
    assert heal_r101_transition(db.get_bind())["keywords"] >= 1
    db.expire_all()
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)
    assert not is_deferral_open(db)


def _fail_the_heal_once(db, monkeypatch) -> None:
    from src.analytics import quarantine_transition as qt

    def _boom(*a, **k):
        raise RuntimeError("disk full")

    with monkeypatch.context() as m:
        m.setattr(qt, "_recompute_quarantined_counters", _boom)
        assert qt.heal_r101_transition(db.get_bind()) == {"skipped": "error"}


def test_a_failed_heal_then_a_reconcile_then_the_heal_does_not_take_anything_out_twice(db, monkeypatch):
    """After a failed attempt the app runs on, and the budgeted reconcile brings the counters to R101 terms before
    the marker exists. The next attempt must leave them there (a one-off subtraction would go below the truth)."""
    from src.analytics.quarantine_transition import heal_r101_transition, prepare_r101_transition

    _old_store(db)
    prepare_r101_transition(db.get_bind())
    _fail_the_heal_once(db, monkeypatch)
    reconcile_keyword_counters(db, budget_s=0)
    heal_r101_transition(db.get_bind())
    kw = _kw(db)
    assert kw.article_count == 2
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)


def test_a_failed_heal_then_a_new_stamp_then_the_heal_does_not_take_anything_out_twice(db, monkeypatch):
    from src.analytics.quarantine_transition import heal_r101_transition, prepare_r101_transition

    arts = _old_store(db)
    prepare_r101_transition(db.get_bind())
    _fail_the_heal_once(db, monkeypatch)
    _stamp(db, arts[1])  # a stamp by the new code while the app runs on: it shifts its own article out
    heal_r101_transition(db.get_bind())
    kw = _kw(db)
    assert kw.article_count == 1
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)


def test_a_deferred_reindex_while_the_recompute_is_owed_keeps_its_own_deferral(db):
    """A deferred re-index (an import's post-swap re-index, a resume started in the unlock window) that runs between
    the two halves must not find a deferral marker R101 opened, adopt it, skip its reconcile, and then have the
    heal close it: its drift would be reported exact. R101 keeps its own row, so the re-index owns and closes its
    own deferral after a complete reconcile."""
    from sqlalchemy import func

    from src.analytics.counter_deferral import is_deferral_open
    from src.analytics.extract import BaselineExtractor
    from src.analytics.quarantine_transition import heal_r101_transition, prepare_r101_transition
    from src.analytics.store import counter_envelope, reindex_articles
    from src.database.models import Keyword, KeywordMention

    arts = _corpus(db)
    reconcile_keyword_counters(db, budget_s=0)
    assert counter_envelope(db).is_exact()
    db.query(Article).filter(Article.id == arts[0].id).update({"quarantined": True}, synchronize_session=False)
    db.commit()  # the pre-R101 stamp: no counter moved
    assert prepare_r101_transition(db.get_bind()) == {"owed": True}
    assert not is_deferral_open(db)
    new = _add(db, 77)
    db.query(Article).filter(Article.id == new.id).update(
        {"content": "Glaciologists measured the Vatnajokull icecap retreating near Hofn harbour during the winter "
                    "expedition season."},
        synchronize_session=False,
    )
    db.commit()
    reindex_articles(db, extractor=BaselineExtractor(), article_ids=[new.id], defer_counters=True)
    heal_r101_transition(db.get_bind())
    db.expire_all()
    live = {
        int(k): int(m)
        for k, m in db.query(KeywordMention.keyword_id, func.sum(KeywordMention.count))
        .join(Article, Article.id == KeywordMention.article_id)
        .filter(Article.quarantined.isnot(True))
        .group_by(KeywordMention.keyword_id)
    }
    drift = [(k.id, k.mention_count, live.get(k.id, 0)) for k in db.query(Keyword)
             if (k.mention_count or 0) != live.get(k.id, 0)]
    assert not drift, drift
    assert not is_deferral_open(db)
    assert counter_envelope(db).is_exact()



# --------------------------------------------------------------------------- open-on-main row 40


def test_the_observatory_breadth_leaves_a_quarantined_articles_outlet_out(db):
    """distinct_sources (the Observatory's radius, every galaxy's breadth) counted the outlet of a page judged not an
    article as one more independent voice."""
    from src.analytics.supergroup_stats import _distinct_source_count

    db.add(Source(name="T", domain="y.test", country="de", language="en"))
    db.commit()
    arts = _corpus(db)
    db.query(Article).filter(Article.id == arts[0].id).update({"source_id": 2}, synchronize_session=False)
    db.commit()
    from src.analytics.store import reindex_articles

    reindex_articles(db, extractor=BaselineExtractor(), article_ids=[arts[0].id])
    kid = _kw(db).id
    assert _distinct_source_count(db, [kid]) == 2
    _stamp(db, arts[0])
    assert _distinct_source_count(db, [kid]) == 1


def test_the_bulletin_country_coverage_leaves_a_quarantined_article_out(db):
    from src.bulletin.coverage import country_coverage
    from src.bulletin.period import Period

    arts = _corpus(db)
    today = datetime.now(UTC).date()
    period = Period(cadence="weekly", start=today - timedelta(days=7), end=today + timedelta(days=1),
                    baseline_start=today - timedelta(days=35))

    def _fr(out: dict) -> dict:
        return next(c for c in out["countries"] if c["country"] == "fr")

    before = _fr(country_coverage(db, period))
    assert before["local"]["articles"] == 3
    _stamp(db, arts[0])
    after = country_coverage(db, period)
    fr = _fr(after)
    assert fr["local"]["articles"] == 2
    term = next(t for t in fr["local"]["terms"] if t["normalized"] == WORD)
    assert term["articles"] == 2


def test_the_rising_galaxy_cards_outlets_and_drill_leave_a_quarantined_article_out(db):
    """The rising-galaxy card filtered its share and growth (_corpus_volume) but counted a quarantined page's outlet in
    distinct_sources and listed the page in its article drill: one card in two scopes."""
    from src.analytics.store import reindex_articles
    from src.analytics.supergroup_rising import _article_ids_windowed, _distinct_sources_windowed

    db.add(Source(name="T", domain="y.test", country="de", language="en"))
    db.commit()
    arts = _corpus(db)
    db.query(Article).filter(Article.id == arts[0].id).update({"source_id": 2}, synchronize_session=False)
    db.commit()
    reindex_articles(db, extractor=BaselineExtractor(), article_ids=[arts[0].id])
    kid = _kw(db).id
    lo, hi = date.today() - timedelta(days=30), date.today() + timedelta(days=1)
    assert _distinct_sources_windowed(db, [kid], lo, hi) == 2
    assert arts[0].id in _article_ids_windowed(db, [kid], lo, hi)
    _stamp(db, arts[0])
    assert _distinct_sources_windowed(db, [kid], lo, hi) == 1
    assert arts[0].id not in _article_ids_windowed(db, [kid], lo, hi)


def test_the_bulletin_first_channel_is_never_a_quarantined_page(db):
    from src.bulletin.period import Period
    from src.bulletin.sections import across_channels

    now = datetime.now(UTC)
    early = _add(db, 0, when=now - timedelta(days=5))
    later = [_add(db, n, when=now - timedelta(days=2)) for n in (1, 2)]
    for a in [early, *later]:
        index_article(db, a, extractor=BaselineExtractor())
    today = now.date()
    period = Period(cadence="weekly", start=today - timedelta(days=7), end=today + timedelta(days=1),
                    baseline_start=today - timedelta(days=35))

    def _first_seen() -> str:
        out = across_channels(db, period, terms=[{"normalized": WORD, "term": WORD}])
        return next(t for t in out["terms"] if t["normalized"] == WORD)["first_seen"]

    assert _first_seen() == (now - timedelta(days=5)).date().isoformat()
    _stamp(db, early)
    assert _first_seen() == (now - timedelta(days=2)).date().isoformat()


def test_the_bulletin_topic_table_counts_no_quarantined_article(db):
    from src.bulletin.period import Period
    from src.bulletin.sections import by_topic_tag
    from src.database.models import KeywordTag

    now = datetime.now(UTC)
    arts = [_add(db, n, when=now - timedelta(days=2)) for n in (0, 1)]
    for a in arts:
        index_article(db, a, extractor=BaselineExtractor())
    kid = db.query(Keyword.id).filter(Keyword.normalized_term == WORD).scalar()
    db.add(KeywordTag(keyword_id=kid, axis="topic", tag="science", source="user"))
    db.commit()
    today = now.date()
    period = Period(cadence="weekly", start=today - timedelta(days=7), end=today + timedelta(days=1),
                    baseline_start=today - timedelta(days=35))

    def _read() -> tuple[int, int, int]:
        out = by_topic_tag(db, period)
        row = next(t for t in out["topics"] if t["topic"] == "science")
        return row["articles"], out["mentions_total"], out["mentions_tagged"]

    articles, total, tagged = _read()
    assert articles == 2 and total > 0
    _stamp(db, arts[0])
    after = _read()
    assert after[0] == 1
    assert after[1] < total and after[2] < tagged


# --------------------------------------------------------------------------- open-on-main row 47


#: Every reader that leaves a salvage stand-in out of a per-source or per-article count from the keyword mentions
#: leaves a quarantined article out beside it (R101). A new stand-in gate in these modules without its R101 twin fails here.
_ROW_47_MODULES = (
    "src/analytics/story_propagation.py",
    "src/analytics/concentration.py",
    "src/analytics/supply_chain_ripple.py",
    "src/analytics/source_topics.py",
    "src/ai_layer/source_tags.py",
    "src/analytics/supergroup_rising.py",
    "src/analytics/supergroup_stats.py",
    "src/bulletin/sections.py",
)


@pytest.mark.parametrize("path", _ROW_47_MODULES)
def test_every_stand_in_gate_on_the_mentions_has_its_r101_twin(path):
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / path).read_text(encoding="utf-8")
    stand_in = src.count("not_a_stand_in_article_id(KeywordMentionRead.article_id)")
    assert stand_in, f"{path} no longer gates stand-ins on the mentions; update this list"
    # R830 (row 408 PR 3): the slice is now ``not_counted`` (quarantined, and imported articles not screened yet).
    # R1179: ``dated_by_day`` is that slice less the tracked law texts, on the figures about days.
    assert src.count("not_counted(KeywordMentionRead.article_id)") + src.count("dated_by_day(KeywordMentionRead.article_id)") >= stand_in


def _two_outlets(db) -> list[Article]:
    from src.analytics.store import reindex_articles

    db.add(Source(name="T", domain="y.test", country="de", language="en"))
    db.commit()
    arts = _corpus(db)
    db.query(Article).filter(Article.id == arts[0].id).update({"source_id": 2}, synchronize_session=False)
    db.commit()
    reindex_articles(db, extractor=BaselineExtractor(), article_ids=[arts[0].id])
    return arts


def test_the_ripple_independence_gate_and_the_story_drill_leave_a_quarantined_article_out(db):
    from src.analytics.story_propagation import _term_article_ids
    from src.analytics.supply_chain_ripple import _source_counts

    arts = _two_outlets(db)
    kid = _kw(db).id
    lo, hi = date.today() - timedelta(days=30), date.today() + timedelta(days=1)
    assert _source_counts(db, [kid], lo, hi) == {kid: 2}
    assert arts[0].id in _term_article_ids(db, kid, lo, hi, 100)
    _stamp(db, arts[0])
    assert _source_counts(db, [kid], lo, hi) == {kid: 1}
    assert arts[0].id not in _term_article_ids(db, kid, lo, hi, 100)


def test_the_source_tag_evidence_floor_counts_no_quarantined_article(db):
    from src.ai_layer.source_tags import select_source_tag_candidates

    arts = _corpus(db)

    def _articles_of_x() -> int:
        items, skipped, _ = select_source_tag_candidates(db, min_articles=1)
        row = next(r for r in [*items, *skipped] if r.domain == "x.test")
        return row.article_count

    assert _articles_of_x() == 3
    _stamp(db, arts[0])
    assert _articles_of_x() == 2


def _junk(db, n: int) -> Article:
    a = Article(
        url=f"https://x.test/?page={n}" if n else "https://x.test/", canonical_url=f"https://x.test/j{n}", source_id=1,
        title="Home", content=f"{WORD} {WORD} menu home{n}", hash=f"junk-mixed-{n}", country="fr", language="en", word_count=3,
        published_at=datetime.now(UTC) - timedelta(days=1), created_at=datetime.now(UTC) - timedelta(days=1),
    )
    db.add(a)
    db.commit()
    index_article(db, a, extractor=BaselineExtractor())
    return a


def _all_counters(db) -> dict:
    db.expire_all()
    return {k.normalized_term: (k.mention_count, k.article_count) for k in db.query(Keyword).order_by(Keyword.id)}


def _old_per_row_stamp(db, to_write: dict[int, str]) -> int:
    """The stamp loop as it was before row 408 PR 3: one guarded UPDATE per article, counters moved for the changed rows."""
    stamped = []
    for aid, signal in to_write.items():
        changed = db.query(Article).filter(Article.id == aid, Article.quarantined.isnot(True)).update(
            {"quarantined": True, "quarantine_reason": signal}, synchronize_session=False
        )
        if changed:
            stamped.append(aid)
    shift_keyword_counters_for_quarantine(db, stamped, quarantined=True)
    db.commit()
    return len(stamped)


def test_the_set_based_stamp_moves_exactly_what_the_per_row_one_did_over_a_mixed_chunk(db, monkeypatch):
    """Row 408 PR 3 (Plan 2026-11-24): the stamp is one guarded UPDATE per reason and chunk, and the counters move only
    for the ids that UPDATE returns as changed. A mixed batch -- several chunks, one article another path stamped
    between the read and the gate -- ends with every counter exactly where the old per-row path left it."""
    import src.analytics.quarantine_job as qj
    from src.database import writer

    monkeypatch.setattr(qj, "_ID_SET_CHUNK", 2)  # four candidates across two chunks
    _corpus(db)
    junk = [_junk(db, n) for n in range(4)]
    plan = qj.default_quarantine_candidates_batch(db, article_ids=[j.id for j in junk], write=False)
    assert plan["quarantined"] == 4, plan

    # The reference: the old per-row path on a snapshot of the same counters, with the same raced row.
    snapshot = _all_counters(db)
    _stamp(db, junk[1])  # the other path, first
    to_write = {j.id: "ref" for j in junk}
    assert _old_per_row_stamp(db, to_write) == 3
    expected = _all_counters(db)
    for j in junk:  # back to the start state, counters and stamps
        _unstamp(db, j)
    assert _all_counters(db) == snapshot

    real = writer.connection_first
    raced = []

    def other_path_first(session):
        if not raced:
            raced.append(1)
            _stamp(session, junk[1])
        return real(session)

    monkeypatch.setattr(writer, "connection_first", other_path_first)
    out = qj.default_quarantine_candidates_batch(db, article_ids=[j.id for j in junk], write=True)
    assert raced and out["newly_written"] == 3, out
    assert _all_counters(db) == expected
    kw = _kw(db)
    assert (kw.mention_count, kw.article_count) == _live_unquarantined(db, kw.id)
