"""An article that gives a day but no time is never ranked within that day (audit A13a-15).

THE GUARD: every surface that says who came first is run here over two same-day articles of which one is day-only, and
fails if it names a first. The last test keeps the list whole: a new file that orders articles oldest first must be added to
it with the reason it makes no such claim, or a run of its own here.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from src.database.models import Article, Base, Source
from src.utils import publish_day as pd
from tests._app_engine import app_sqlite_engine

ROOT = Path(__file__).resolve().parents[1]
DAY = datetime(2026, 12, 20)
TIMED = datetime(2026, 12, 20, 9, 30)
_TEXT = (
    "The central bank raised interest rates by half a point today amid persistent inflation and a tight labour market, "
    "signalling that further tightening could follow before the end of the year if price pressures do not ease soon."
)


# --- the rule ------------------------------------------------------------- #
def test_midnight_means_a_day_and_is_shown_as_one():
    assert pd.is_day_only(DAY) and not pd.is_day_only(TIMED) and not pd.is_day_only(None)
    assert pd.shown_moment(DAY) == "2026-12-20" and pd.shown_moment(TIMED) == "2026-12-20T09:30:00"
    assert pd.shown_moment(None) is None
    assert pd.shown_text("2026-12-20T00:00:00") == pd.shown_text("2026-12-20 00:00:00+00:00") == "2026-12-20"
    assert pd.shown_text("2026-12-20T00:00:01") == "2026-12-20T00:00:01"


@pytest.mark.parametrize("moments,firsts", [
    ([DAY, TIMED], [0, 1]), ([DAY, DAY], [0, 1]), ([TIMED, TIMED + timedelta(hours=1)], [0]), ([TIMED, TIMED], [0, 1]),
    ([TIMED + timedelta(hours=1), TIMED, DAY], [1, 2]), ([DAY - timedelta(days=1), TIMED], [0]), ([None, TIMED], [1]), ([None], []),
])
def test_possible_firsts(moments, firsts):
    assert pd.possible_firsts(range(len(moments)), lambda i: moments[i]) == firsts


@pytest.mark.parametrize("url,yes", [
    ("https://a.example/2026/12/20/x", True), ("https://a.example/x-2026-12-20", True), ("https://a.example/2026/12/21/x", False),
    ("https://a.example/x", False), (None, False),
])
def test_address_day(url, yes):
    assert pd.is_address_day(DAY, None, url) is yes
    assert pd.is_address_day(TIMED, url) is False


def test_the_note_counts_and_is_absent_when_every_article_has_a_time():
    note = pd.order_note([(DAY, ("https://a.example/2026/12/20/x",)), (DAY, ("https://a.example/x",)), (TIMED, ()), (None, ())])
    assert note["vars"] == {"n": 2, "total": 4, "address": 1} and "{" not in note["text"]
    assert pd.order_note([(TIMED, ()), (None, ())]) is None


# --- the surfaces --------------------------------------------------------- #
@pytest.fixture()
def corpus(monkeypatch, tmp_path):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()

    def add(moments, texts=None, dated_address=False):
        out = []
        for i, moment in enumerate(moments):
            src = Source(name=f"Outlet {i}", domain=f"o{i}.example", country="fr", language="en")
            s.add(src)
            s.flush()
            path = f"{moment:%Y/%m/%d}/x" if dated_address and moment else "x"
            a = Article(url=f"https://o{i}.example/{path}", canonical_url=f"https://o{i}.example/{path}", source_id=src.id,
                        title="Rates decision", content=(texts or [_TEXT] * len(moments))[i], hash=f"h{i}", language="en",
                        published_at=moment, created_at=datetime.now(UTC).replace(tzinfo=None))
            s.add(a)
            out.append(a)
        s.commit()
        return out

    s.add_articles = add
    return s


def _today(hour: int = 0) -> datetime:
    return datetime.combine((datetime.now(UTC) - timedelta(days=2)).date(), datetime.min.time()) + timedelta(hours=hour)


def test_the_story_card_names_no_earliest_outlet(corpus):
    from src.briefing.producers import story_lineage

    # Outlet 0 gives a day only (read from its address); outlet 1 truly ran it at 01:00; two echo it later.
    corpus.add_articles([_today(), _today(1), _today(5), _today(9)], dated_address=True)
    (card,) = story_lineage(corpus)
    assert "traces earliest" not in card.summary
    assert "their order is not known: Outlet 0, Outlet 1." in card.summary
    assert card.signal["primary_source"] is None
    assert "Articles here with a date but no time: 1 of 4" in card.caveat and "Of these, 1 have" in card.caveat
    assert ("Copies that may be the earliest", "2") in [(r["label"], r["value"]) for r in card.trigger["math"]]
    assert "T00:00" not in json.dumps(card.signal)


def test_the_story_card_still_names_the_earliest_when_every_copy_has_a_time(corpus):
    from src.briefing.producers import story_lineage

    corpus.add_articles([_today(3), _today(1), _today(5), _today(9)])
    (card,) = story_lineage(corpus)
    assert "traces earliest to Outlet 1." in card.summary and card.signal["primary_source"] == "Outlet 1"
    assert "no time" not in card.caveat


def test_lineage_has_no_primary_when_the_first_day_is_unordered():
    from src.signals.lineage import trace_lineage

    docs = [{"id": "a", "source": "A", "text": "x", "published_at": DAY}, {"id": "b", "source": "B", "text": "x", "published_at": TIMED}]
    lin = trace_lineage(docs)
    assert lin.primary is None and [i.doc_id for i in lin.firsts] == ["a", "b"]


def test_coordination_reports_no_hours_from_a_day():
    from src.signals.coordination import detect_coordination

    def span(*moments):
        docs = [{"id": str(i), "source": f"S{i}", "text": _TEXT, "published_at": m} for i, m in enumerate(moments)]
        (actor,) = detect_coordination(docs).actors
        return actor.median_span_hours

    assert span(DAY, DAY) is None and span(DAY, TIMED) is None and span(TIMED, TIMED + timedelta(hours=2)) == 2


def test_the_echo_card_says_why_it_has_no_hours(corpus):
    from src.briefing.producers import echo_chamber

    corpus.add_articles([_today(), _today(1), _today(2), _today(3)])
    (card,) = echo_chamber(corpus)
    assert card.signal["median_span_hours"] is None and "Articles here with a date but no time: 1 of 4" in card.caveat


def test_a_quarantined_article_is_neither_named_nor_counted(corpus):
    from src.briefing.producers import story_lineage
    from src.integrity.profile import source_profile

    arts = corpus.add_articles([_today(), _today(1), _today(5), _today(9)])
    arts[0].quarantined = True
    corpus.commit()
    (card,) = story_lineage(corpus)
    assert "traces earliest to Outlet 1." in card.summary and "Outlet 0" not in card.summary
    profile = source_profile(corpus, "Outlet 1")["dimensions"]
    assert profile["novelty"]["mean_ratio"] == 1 and "Outlet 0" not in profile["coordination"]["actors"][0]["co_sources"]
    hidden = source_profile(corpus, "Outlet 0")["dimensions"]
    assert hidden["output_capacity"]["articles"] == 0 and not hidden["coordination"]["is_member"]


def test_exports_write_a_day_as_a_day(corpus):
    from src.analytics.claim_bundle import _article_record
    from src.reporting.evidence import _article_item

    (day, timed) = corpus.add_articles([DAY, TIMED])
    assert _article_item(day)["published_at"] == "2026-12-20" and _article_item(timed)["published_at"] == "2026-12-20T09:30:00"
    assert "2026-12-20T00:00" not in json.dumps(_article_record(day, None, full_text=False), default=str)


def test_novelty_scores_no_original_within_an_unordered_day():
    from src.signals.novelty import novelty_scores_by_day

    out = novelty_scores_by_day([("day", _TEXT, DAY), ("timed", _TEXT, TIMED), ("later", _TEXT, DAY + timedelta(days=1))])
    assert out["day"] is None and out["timed"] is None and out["later"].ratio == 0
    out = novelty_scores_by_day([("first", _TEXT, TIMED), ("echo", _TEXT, TIMED + timedelta(hours=1))])
    assert out["first"].ratio == 1 and out["echo"].ratio == 0
    # A day-only article with wording of its own has one answer whatever the order was.
    own = "Glaciers in the Alps lost a third of their ice in twenty years, a study of satellite images found this week."
    assert novelty_scores_by_day([("own", own, DAY), ("timed", _TEXT, TIMED)])["own"].ratio == 1


def test_the_source_profile_leaves_the_unordered_out_and_says_so(corpus):
    from src.integrity.profile import source_profile

    corpus.add_articles([_today(), _today(1)])
    novelty = source_profile(corpus, "Outlet 0")["dimensions"]["novelty"]
    assert novelty["mean_ratio"] is None and novelty["n"] == 0 and novelty["n_order_unknown"] == 1
    assert novelty["order_note"]["vars"] == {"n": 1, "total": 2, "address": 0}


def test_story_propagation_names_every_source_of_the_first_day(corpus, monkeypatch):
    from src.briefing import producers

    corpus.add_articles([_today()])
    note = pd.order_note([(DAY, ())])
    item = {"term": "rates", "keyword_id": 1, "distinct_sources": 3, "span_days": 2, "first_source": None,
            "first_sources": ["A", "B"], "first_seen": "2026-12-20", "last_seen": "2026-12-22", "article_ids": [1], "n_articles": 1,
            "order_note": note, "cascade": [{"source": s, "first_seen": d, "gap_days": 0} for s, d in
                                            (("A", "2026-12-20"), ("B", "2026-12-20"), ("C", "2026-12-22"))]}
    monkeypatch.setattr("src.analytics.story_propagation.find_story_propagation", lambda _s: {"items": [item], "method": "m"})
    (card,) = producers.story_propagation(corpus)
    assert "first carried by" not in card.summary and "their order is not known: A, B." in card.summary
    assert note["text"] in card.caveat


# --- the list stays whole -------------------------------------------------- #
#: Files that read articles oldest first, or take the least publication time, and why each is fine.
REVIEWED = {
    "src/analytics/claim_workspace.py": "the claim trail: tests/test_claim_workspace.py runs it; the other two reads are day spans",
    "src/analytics/corpus_files.py": "a date span, shown as days",
    "src/analytics/passport.py": "a date span, shown as days",
    "src/analytics/queries.py": "a date span, shown as days",
    "src/api/reporting.py": "a date span, shown as days",
    "src/backup/merge.py": "a date span, shown as days",
    "src/briefing/producers.py": "the corpus's age in days",
    "src/bulletin/stories.py": "the reading order of a story's excerpts; each carries its own date, no first is named",
    "src/integrity/profile.py": "novelty: run above",
}
_ORDERS = re.compile(r"published_at[^\n]*\.asc\(\)|sorted\([^#\n]*published_at|\bmin\([^#\n]*published_at|\.sort\([^#\n]*published_at")


def test_every_file_that_orders_articles_oldest_first_is_reviewed():
    found = {
        p.relative_to(ROOT).as_posix() for p in (ROOT / "src").rglob("*.py") if _ORDERS.search(p.read_text(encoding="utf-8"))
    }
    assert found == set(REVIEWED), (
        "an article with a date but no time has no place within its day (src/utils/publish_day.py): use possible_firsts and "
        "order_note, add a run above, then list the file here"
    )


def test_the_note_is_in_every_language():
    for path in sorted((ROOT / "src/static/locales").glob("??.json")):
        text = json.loads(path.read_text(encoding="utf-8"))[pd.ORDER_NOTE]
        assert all(hole in text for hole in ("{n}", "{total}", "{address}")), path.name
