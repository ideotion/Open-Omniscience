"""Row 466 (R853 condition 4): a super-group sparkline that includes articles drawn at their collection date carries the
same mark as the trending cards, counted over exactly what the sparkline sums.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from src.analytics import supergroup_stats as ss
from src.analytics import undated as u
from src.analytics.extract import BaselineExtractor
from src.analytics.store import index_article
from src.api.insights import list_supergroups
from src.database.models import (
    Article,
    Base,
    Keyword,
    KeywordSuperGroup,
    KeywordSuperGroupMember,
    Source,
)
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]
_BODY = ("Flooding displaced thousands across the northern delta region. Officials said the flooding would continue. ") * 6


def _db():
    eng = app_sqlite_engine(":memory:")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng)()


def _seed(db):
    now = datetime.now(UTC).replace(microsecond=0)
    old = now - timedelta(days=60)
    src = Source(name="d.example", domain="d.example")
    db.add(src)
    db.flush()
    rows = {
        "dated": {"published_at": now, "created_at": now},
        "undated": {"published_at": None, "created_at": now},
        "feed": {"published_at": None, "created_at": now, "feed_entry_published_at": now - timedelta(hours=3)},
        "quarantined": {"published_at": None, "created_at": now, "quarantined": True},
        "old": {"published_at": None, "created_at": old},  # outside the 7-day sparkline window
    }
    for key, kw in rows.items():
        a = Article(source_id=src.id, url=f"https://d.example/{key}", canonical_url=f"https://d.example/{key}",
                    title=f"Delta flooding {key}", content=_BODY + key, hash=f"h-{key}", **kw)
        db.add(a)
        db.flush()
        index_article(db, a, extractor=BaselineExtractor())
    term = db.execute(select(Keyword.normalized_term).where(Keyword.normalized_term.like("%flood%"))).scalars().first()
    sg = KeywordSuperGroup(name="Water")
    db.add(sg)
    db.flush()
    db.add(KeywordSuperGroupMember(supergroup_id=sg.id, normalized_term=term))
    db.commit()


def test_the_sparkline_group_counts_its_own_window_and_slice():
    db = _db()
    try:
        _seed(db)
        g = next(x for x in list_supergroups(series_top=5, db=db)["supergroups"] if x["name"] == "Water")
        assert g["series"], g
        b = g["undated"]
        # undated + feed; the quarantined one is not in the sparkline, the 60-day-old one is outside its window
        assert b["kind"] == u.KIND_COLLECTION and b["n"] == 2 and b["feed_dated"] == 1
    finally:
        db.close()


def test_a_group_without_a_sparkline_carries_no_block():
    db = _db()
    try:
        _seed(db)
        g = next(x for x in list_supergroups(series_top=0, db=db)["supergroups"] if x["name"] == "Water")
        assert "undated" not in g and "series" not in g
    finally:
        db.close()


def test_an_id_set_past_one_bound_list_is_not_counted_never_partial():
    db = _db()
    try:
        b = ss.undated_block(db, set(range(1, ss._IN_CHUNK + 2)), days=7)
        assert b["n"] is None and b["feed_dated_reason"] == "not_counted"
        assert ss.undated_block(db, set(), days=7)["n"] == 0
    finally:
        db.close()


def test_the_card_draws_the_mark_beside_its_sparkline():
    src = (ROOT / "src" / "static" / "app-insights.js").read_text(encoding="utf-8")
    assert re.search(r"dashChartSvg\([\s\S]{0,300}\)\}\$\{ooUndatedMark\(g\.undated\)\}</div>", src)
