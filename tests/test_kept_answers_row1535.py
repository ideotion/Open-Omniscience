"""Row 1535: the five heaviest pages show the answers of Home's last refresh, with their date, and never one the library has outlived.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import dataclasses
from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from src.analytics import kept_answers, window_pass
from src.analytics.concentration import find_buried_topics, find_flooded_topics
from src.analytics.corpus_epoch import bump_corpus_epoch
from src.analytics.emergence import find_manufactured_emergence
from src.analytics.queries import map_data
from src.analytics.story_propagation import find_story_propagation
from tests.test_concentration_bounded_reads import db  # noqa: F401 - a fixture
from tests.test_window_pass_row1535 import _library, _today_is_now  # noqa: F401 - a fixture

LIVE = {"bury": find_buried_topics, "flood": find_flooded_topics, "emergence": find_manufactured_emergence,
        "propagation": find_story_propagation, "map": map_data}
PAGES = {
    "/api/signals/bury": "find_buried_topics", "/api/signals/flood": "find_flooded_topics", "/api/insights/flooded-topics": "find_flooded_topics",
    "/api/insights/manufactured-emergence": "find_manufactured_emergence", "/api/signals/story-propagation": "find_story_propagation",
    "/api/insights/map": "map_data",
}


@pytest.fixture(autouse=True)
def _nothing_kept():
    kept_answers.forget()
    yield
    kept_answers.forget()


@pytest.fixture()
def big(db, monkeypatch):  # noqa: F811
    """A library whose reading counts as slow, read once."""
    _library(db, 4)
    monkeypatch.setattr(kept_answers, "WORTH_KEEPING_S", 0.0)
    assert kept_answers.refresh(db)["kept"]
    return db


def _plain(out: dict) -> dict:
    return {k: v for k, v in out.items() if k not in ("kept", "computed_at")}


@pytest.mark.parametrize("name", list(LIVE))
def test_the_kept_answer_is_the_live_one_with_its_date(big, name):
    kept = kept_answers.answer(big, name)
    more = {} if name == "map" else {"max_items": kept_answers.MOST_ITEMS}
    assert _plain(kept) == LIVE[name](big, **more)
    assert kept["kept"] is True and kept["computed_at"].endswith("+00:00")
    if name != "map":
        fewer = kept_answers.answer(big, name, items=1)
        assert _plain(fewer) == LIVE[name](big, max_items=1)
        assert kept_answers.answer(big, name, items=kept_answers.MOST_ITEMS + 1) is None


def test_a_library_with_one_country_under_two_spellings_keeps_no_map(db, monkeypatch):  # noqa: F811
    """No migration leaves such a file; what is counted per spelling cannot be joined into one top list afterwards."""
    _library(db, 4)
    monkeypatch.setattr(kept_answers, "WORTH_KEEPING_S", 0.0)
    db.execute(sa.text("UPDATE keyword_mentions SET country='FRA' WHERE country='fr' AND article_id % 2 = 0"))
    db.commit()
    assert dict(db.execute(sa.text("SELECT country, 1 FROM keyword_mentions WHERE country IN ('fr', 'FRA') GROUP BY country")).all()) == {"fr": 1, "FRA": 1}
    assert kept_answers.refresh(db)["kept"]
    assert kept_answers.answer(db, "map") is None
    assert all(kept_answers.answer(db, name) is not None for name in LIVE if name != "map")


def test_another_question_is_read_live(big):
    for name, asked in (("bury", {"window_days": 31}), ("flood", {"z_min": 2.6}), ("emergence", {"min_sources": 4}),
                        ("propagation", {"lookback_days": 20}), ("map", {"days": 31}), ("map", {"kind": "term"}), ("map", {"days": None})):
        assert kept_answers.answer(big, name, **asked) is None, (name, asked)
    assert kept_answers.answer(big, "map", days=30, kind=None, top_per_area=5) is not None


def test_a_change_of_the_library_or_of_the_filters_voids_every_answer(big, monkeypatch, tmp_path):
    from src.analytics import filters

    assert kept_answers.answer(big, "map") is not None
    monkeypatch.setattr(filters, "_path", lambda: tmp_path / "keyword_filter.json")
    filters.add_excluded("anything")
    assert all(kept_answers.answer(big, name) is None for name in LIVE)
    filters.remove_excluded("anything")
    assert kept_answers.answer(big, "map") is not None
    bump_corpus_epoch(big, reason="a source was deleted")
    assert all(kept_answers.answer(big, name) is None for name in LIVE)


def test_a_source_whose_deletion_has_begun_is_not_shown(big):
    from src.database.models import DerivedMeta
    from src.database.segment_delete import INTENT_PREFIX

    big.add(DerivedMeta(key=INTENT_PREFIX + "1", value="{}"))  # before the epoch moves
    big.commit()
    assert all(kept_answers.answer(big, name) is None for name in LIVE)


def test_a_library_closed_wiped_or_replaced_takes_the_answers_with_it(big, monkeypatch):
    from src.api import (  # noqa: F401 - the wipe and the restore's swap call invalidate
        insights,
        served_cache,
    )
    from src.database.session import dispose_engine

    for gone in (dispose_engine, served_cache.invalidate):
        assert kept_answers.refresh(big)["kept"]
        gone()
        assert kept_answers._kept is None, gone
    real = kept_answers.read_window

    def wiped_meanwhile(session, **kw):
        out = real(session, **kw)
        served_cache.invalidate()
        return out

    monkeypatch.setattr(kept_answers, "read_window", wiped_meanwhile)
    assert not kept_answers.refresh(big)["kept"] and kept_answers._kept is None


def test_what_cannot_be_checked_is_not_shown(big, monkeypatch):
    from src.analytics import filters

    monkeypatch.setattr(filters, "settings_fingerprint", lambda: 1 / 0)
    assert kept_answers.answer(big, "map") is None


def test_a_change_while_it_reads_keeps_nothing_and_a_stop_keeps_what_was(big, monkeypatch):
    before = kept_answers.answer(big, "map")
    assert kept_answers.refresh(big, should_stop=lambda: True) == {"kept": False, "why": "stopped"}
    assert kept_answers.answer(big, "map") == before
    real = window_pass.read_window

    def changed_meanwhile(session, **kw):
        out = real(session, **kw)
        bump_corpus_epoch(session, reason="meanwhile")
        return out

    monkeypatch.setattr(kept_answers, "read_window", changed_meanwhile)
    assert not kept_answers.refresh(big)["kept"]
    assert kept_answers.answer(big, "map") is None


def test_a_small_library_and_an_old_answer_are_read_live(big, monkeypatch):
    monkeypatch.setattr(kept_answers, "KEPT_FOR_S", -1.0)
    assert kept_answers.answer(big, "map") is None
    monkeypatch.setattr(kept_answers, "KEPT_FOR_S", 3600.0)
    slept = dataclasses.replace(kept_answers._kept, computed_at=kept_answers._kept.computed_at - timedelta(days=3))
    monkeypatch.setattr(kept_answers, "_kept", slept)
    assert kept_answers.answer(big, "map") is None, "the monotonic clock stood still while the computer slept"
    monkeypatch.undo()
    assert kept_answers.answer(big, "map") is None, "this library is read in well under the real threshold"
    assert kept_answers.for_a_card(big, "flood", items=12) is None, "outside Home's refresh a card reads for itself"
    with kept_answers.for_the_cards():
        assert kept_answers.for_a_card(big, "flood", items=12) is not None


def test_the_operator_s_own_flood_settings_are_the_card_s_question(db, monkeypatch):  # noqa: F811
    from src.briefing import catalog

    _library(db, 4)
    monkeypatch.setattr(kept_answers, "WORTH_KEEPING_S", 0.0)
    own = {"recent_days": 7, "baseline_days": 60, "min_recent_articles": 8, "min_share": 0.25, "z_min": 2.5}
    monkeypatch.setattr(catalog, "settings_for", lambda name: own)
    assert kept_answers.refresh(db)["kept"]
    assert _plain(kept_answers.answer(db, "flood", **own)) == find_flooded_topics(db, max_items=100, **own)
    assert kept_answers.answer(db, "flood", recent_days=7, z_min=2.5) is None, "a page asks with the defaults, not with these"
    monkeypatch.setattr(catalog, "settings_for", lambda name: own | {"recent_days": 9})
    assert kept_answers.refresh(db)["kept"]
    assert kept_answers.answer(db, "flood", **own | {"recent_days": 9}) is None and kept_answers.answer(db, "bury") is not None


def test_the_pages_show_it_and_home_reads_the_weeks_once(monkeypatch):
    """Every page's own defaults are the question that was answered, and Home's four cards and the pages together read once."""
    from src.api.main import app
    from src.briefing import service
    from src.database.session import session_scope

    monkeypatch.setattr(kept_answers, "WORTH_KEEPING_S", 0.0)
    reads = []
    real = kept_answers.read_window
    monkeypatch.setattr(kept_answers, "read_window", lambda session, **kw: reads.append(1) or real(session, **kw))
    with TestClient(app) as client, session_scope() as s:
        s.execute(sa.text("SELECT 1"))
        live = _count_live(monkeypatch)
        service.refresh_briefing(s)
        assert reads == [1]
        assert live and all(live), "a card read the weeks for itself in Home's refresh"
        del live[:]
        for path in PAGES:
            out = client.get(path)
            assert out.status_code == 200 and out.json()["kept"] is True and out.json()["computed_at"], path
        assert live == []


def _count_live(monkeypatch) -> list[bool]:
    """Each call of a finder from now on: whether it was handed the one reading."""
    from src.analytics import concentration, emergence, queries, story_propagation

    seen: list[bool] = []
    for module, name in ((concentration, "find_buried_topics"), (concentration, "find_flooded_topics"),
                         (emergence, "find_manufactured_emergence"), (story_propagation, "find_story_propagation"), (queries, "map_data")):
        real = getattr(module, name)

        def counted(session, *a, _real=real, **kw):
            seen.append(kw.get("tallies") is not None)
            return _real(session, *a, **kw)

        counted.__signature__ = __import__("inspect").signature(real)
        monkeypatch.setattr(module, name, counted)
    return seen
