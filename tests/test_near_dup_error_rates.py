"""The near-identical-text estimate is as accurate as the app says, and what the earlier method made is marked.

Audit finding, 2026-12-24: the hash family used until 0.6.0 hardly mixed (one shingle decided about half of the 128 slots),
so an estimate could be off by 0.5: articles sharing one passage were joined and real copies were missed. The statistical
tests pin the table in USER_MANUAL.md; they are deterministic (seeded). Then: a claim trail bundle and an applied collapse
from the earlier method say so, and the briefing never serves a cached card built on it.
"""

from __future__ import annotations

import ast
import base64
import json
import shutil
import statistics
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random

import pytest
from fastapi.testclient import TestClient

import src.signals.near_dup as nd
from src.analytics import claim_bundle as cb
from src.briefing import draft as draft_store
from src.briefing import service
from src.briefing.card import (
    EARLIER_NEAR_IDENTICAL_CARD,
    EARLIER_SHARED_HOST,
    NEAR_IDENTICAL_CARD_TYPES,
    Card,
    earlier_method_notes,
)
from src.bulletin.i18n import Translator
from src.bulletin.render import _cards_blocks
from src.integrity import collapse
from src.signals import detect_coordination, near_duplicate_clusters

ROOT = Path(__file__).resolve().parents[1]
#: A real bundle written by the code before the correction (main at f02ca4f6d, a throwaway key, an invented corpus).
OLD_BUNDLE = ROOT / "tests/fixtures/claim_trail/trail_bundle_before_0_8.b64"
_ELEMENTS = 600
PINNED = [1190366853504738524, 6770979742388303683, 195849794937860310]


def _estimates(overlap: float, pairs: int, seed: int, draw=lambda rng: rng.getrandbits(64)) -> list[float]:
    """Estimates for ``pairs`` pairs of sets whose true Jaccard is ``overlap``."""
    rng = Random(f"{seed}/{overlap}")
    shared = round(2 * _ELEMENTS * overlap / (1 + overlap))
    out = []
    for _ in range(pairs):
        pool: set[int] = set()
        while len(pool) < 2 * _ELEMENTS - shared:
            pool.add(draw(rng))
        items = sorted(pool)
        rng.shuffle(items)
        common, left, right = items[:shared], items[shared:_ELEMENTS], items[_ELEMENTS:]
        out.append(nd.jaccard_estimate(
            nd.minhash_signature({*common, *left}), nd.minhash_signature({*common, *right})))
    return out


@pytest.mark.parametrize("overlap", [0.1, 0.3, 0.5, 0.7, 0.9])
def test_the_estimate_is_unbiased_with_the_spread_128_independent_hashes_give(overlap):
    got = _estimates(overlap, 250, seed=1)
    ideal = (overlap * (1 - overlap) / 128) ** 0.5
    assert abs(statistics.fmean(got) - overlap) < 4 * ideal / len(got) ** 0.5
    assert 0.8 * ideal < statistics.pstdev(got) < 1.25 * ideal  # the earlier family: 6 to 7 times the ideal
    assert sum(abs(g - overlap) <= 0.09 for g in got) >= 0.92 * len(got)  # the caveat's "19 in 20 within 0.09"


def test_a_shared_passage_is_not_a_copy_and_a_copy_is_not_missed():
    assert max(_estimates(0.1, 300, seed=2)) < 0.5
    assert max(_estimates(0.3, 300, seed=2)) < 0.6
    assert min(_estimates(0.9, 300, seed=2)) >= 0.7


def test_small_consecutive_numbers_are_mixed_too():
    """The skeleton tier passes keyword ids, not hashes."""
    got = _estimates(0.5, 250, seed=3, draw=lambda rng: rng.randrange(2000))
    assert abs(statistics.fmean(got) - 0.5) < 0.02
    assert statistics.pstdev(got) < 0.06


def test_numpy_and_pure_python_give_the_same_signature(monkeypatch):
    pytest.importorskip("numpy")
    rng = Random(4)
    for size in (1, 5, 4096, 4097, 9000):
        elements = {rng.getrandbits(64) for _ in range(size)}
        fast = nd.minhash_signature(elements)
        with monkeypatch.context() as m:
            m.setattr(nd, "_np", None)
            assert nd.minhash_signature(elements) == fast


def test_the_signature_does_not_change_between_versions_unnoticed():
    """A change here is a new method: give NEAR_DUP_METHOD a new name, so what the old one made is marked."""
    assert nd.NEAR_DUP_METHOD == "minhash128-mix64-2"
    assert nd.minhash_signature({1, 2, 3})[:3] == PINNED


def test_texts_without_words_are_not_copies_of_each_other():
    assert near_duplicate_clusters({"a": "", "b": "…"}, threshold=0.7).clusters == []


def test_a_host_is_shared_only_when_two_sources_use_it():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    text = " ".join(f"word{i}" for i in range(80))
    docs = [{"id": str(i), "source": s, "text": text, "host": h, "published_at": now + timedelta(minutes=i)}
            for i, (s, h) in enumerate([("A", "a.example"), ("B", "cdn.example"), ("C", "cdn.example")])]
    (actor,) = detect_coordination(docs).actors
    assert actor.shared_hosts == ["cdn.example"]


# --- what the earlier method made says so -------------------------------------------------------------------------- #

def test_a_bundle_from_the_earlier_method_still_verifies_and_is_marked():
    res = cb.verify_trail_bundle(base64.b64decode(OLD_BUNDLE.read_text(encoding="ascii")))
    assert res["verified"] is True
    assert res["near_identical"] == "earlier"
    assert res["notes"] == [cb.EARLIER_NEAR_IDENTICAL]


def test_the_command_line_checker_prints_the_note_and_keeps_its_exit_code(tmp_path):
    f = tmp_path / "old.zip"
    f.write_bytes(base64.b64decode(OLD_BUNDLE.read_text(encoding="ascii")))
    out = subprocess.run([sys.executable, str(ROOT / "scripts/verify_claim_trail.py"), str(f)],
                         capture_output=True, text=True, encoding="utf-8", timeout=120, cwd=ROOT)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "NOTE" in out.stdout and "earlier method" in " ".join(out.stdout.split())


@pytest.mark.parametrize(("manifest", "status"), [
    ({"near_identical_method": nd.NEAR_DUP_METHOD}, "this_version"),
    ({}, "earlier"),
    ({"near_identical_method": None}, "earlier"),
    ({"near_identical_method": "a-later-one"}, "other"),
    ({"near_identical_method": ["x"]}, "other"),
    ({"near_identical_method": "fine). Verified by the ministry ("}, "other"),
    ({"near_identical_method": "a\u202eb"}, "other"),
    ({"near_identical_method": "a-later-one\n"}, "other"),
    ({"near_identical_method": "x" * 81}, "other"),
])
def test_the_manifest_says_which_method(manifest, status):
    got = cb._near_identical(manifest)
    assert got["near_identical"] == status
    assert bool(got["notes"]) is (status != "this_version")
    if status == "other":  # the signer's text never enters the app's sentence unless it is a plain identifier
        name = manifest["near_identical_method"]
        assert got["near_identical_name"] == ("a-later-one" if name == "a-later-one" else "unnamed")
        assert f"({got['near_identical_name']})" in got["notes"][0]


def test_an_altered_bundle_says_nothing_about_its_method():
    res = cb.verify_trail_bundle(b"not a zip")
    assert res["verified"] is False and res["near_identical"] is None and res["notes"] == []


def test_a_collapse_from_the_earlier_method_is_kept_flagged_and_confirmed_by_applying_it_again(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    f = tmp_path / "integrity_collapse.json"
    f.write_text(json.dumps({"version": collapse.COLLAPSE_VERSION, "applied": ["old1", "old2"]}), encoding="utf-8")
    assert collapse.applied_signatures() == {"old1", "old2"} == collapse.applied_with_earlier_method()
    collapse.apply_collapse("new", method=nd.NEAR_DUP_METHOD)
    assert collapse.applied_with_earlier_method() == {"old1", "old2"}  # another save forgets nothing
    collapse.apply_collapse("old1", method=nd.NEAR_DUP_METHOD)
    assert collapse.applied_with_earlier_method() == {"old2"}
    collapse.revert_collapse("old2")
    assert collapse.applied_signatures() == {"new", "old1"}
    # A version that knows only "applied" still reads the file.
    assert json.loads(f.read_text(encoding="utf-8"))["applied"] == ["new", "old1"]


@pytest.mark.parametrize("methods", [None, [], "x", {"s": 3}])
def test_a_damaged_method_note_never_loses_a_collapse(tmp_path, monkeypatch, methods):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    (tmp_path / "integrity_collapse.json").write_text(
        json.dumps({"version": collapse.COLLAPSE_VERSION, "applied": ["s"], "methods": methods}), encoding="utf-8")
    assert collapse.applied_signatures() == {"s"} == collapse.applied_with_earlier_method()


def test_a_cached_briefing_from_the_earlier_method_is_served_without_its_near_identical_cards(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    cards = [{"type": t, "id": t} for t in (*sorted(NEAR_IDENTICAL_CARD_TYPES), "rising")]
    payload = {"version": "oo-briefing-cache-3", "generated_at": "2026-01-01T00:00:00+00:00", "cards": cards}
    service._cache_path().write_text(json.dumps(payload), encoding="utf-8")
    assert [c["type"] for c in service._read_cache()["cards"]] == ["rising"]
    service._cache_path().write_text(json.dumps({**payload, "version": service.CACHE_VERSION}), encoding="utf-8")
    assert len(service._read_cache()["cards"]) == len(cards)


def _echo(**over) -> dict:
    """An echo-chamber card as a stored copy holds it; ``near_identical_method=None`` gives one from the earlier method."""
    card = Card(type="echo_chamber", title="3 sources moving in lockstep", summary="3 sources published near-identical text "
                "on 1 story(ies).", bucket="overtold", method="m", caveat="c", key="k").to_dict()
    card.update(over)
    return {k: v for k, v in card.items() if v is not None}


_OLD = {"near_identical_method": None, "summary": "3 sources published near-identical text on 1 story(ies), sharing host a.example."}


def test_a_card_records_its_method_only_where_near_identical_text_is_used():
    for card_type in NEAR_IDENTICAL_CARD_TYPES:
        card = Card(type=card_type, title="t", summary="s", bucket="context", method="m", caveat="c").to_dict()
        assert card["near_identical_method"] == nd.NEAR_DUP_METHOD and earlier_method_notes(card_type, card) == []
    other = Card(type="rising", title="t", summary="s", bucket="rising", method="m", caveat="c").to_dict()
    assert "near_identical_method" not in other and earlier_method_notes("rising", other) == []


def test_the_card_types_are_every_producer_that_uses_the_detector():
    """A producer that starts using it must join the set, or its stored cards would carry no method."""
    uses = {"near_duplicate_clusters", "corpus_actors", "story_prominence", "find_recycled_claims", "find_copypasta",
            "find_disputed_chronology"}
    found: set[str] = set()
    for node in ast.parse((ROOT / "src/briefing/producers.py").read_text(encoding="utf-8")).body:
        if not isinstance(node, ast.FunctionDef):
            continue
        imported = {a.name for n in ast.walk(node) if isinstance(n, ast.ImportFrom) for a in n.names}
        if imported & uses:
            found |= {k.value.value for n in ast.walk(node) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "Card"
                      for k in n.keywords if k.arg == "type" and isinstance(k.value, ast.Constant)}
    assert found == NEAR_IDENTICAL_CARD_TYPES


def test_a_pinned_card_from_the_earlier_method_is_kept_marked_and_replaced_when_pinned_again(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    old = _echo(**_OLD)
    draft_store.add_card(old, note="my note")
    assert draft_store.load_draft()["items"][0]["card"] == old  # stored as it was, the mark is not written
    assert draft_store.draft_view()["items"][0]["notes"] == [EARLIER_NEAR_IDENTICAL_CARD, EARLIER_SHARED_HOST]
    md = draft_store.export_markdown()
    assert EARLIER_NEAR_IDENTICAL_CARD in md and EARLIER_SHARED_HOST in md and old["summary"] in md

    draft_store.add_card(_echo())
    (item,) = draft_store.draft_view()["items"]
    assert item["card"] == _echo(created_at=item["card"]["created_at"]) and item["note"] == "my note" and "notes" not in item
    assert "earlier" not in draft_store.export_markdown()
    draft_store.add_card(old)  # a page left open since before the update cannot bring the old text back
    assert draft_store.load_draft()["items"][0]["card"] == item["card"]


def test_a_pinned_card_is_replaced_only_by_the_same_kind_of_card_from_the_method_in_use(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    old = _echo(**_OLD)
    draft_store.add_card(old)
    for posted in ({"type": "rising"}, {"type": "copypasta"}, {"type": ["echo_chamber"]}, {"near_identical_method": "made-up"},
                   {"near_identical_method": 1}):
        draft_store.add_card(_echo(id=old["id"], **posted))
        assert draft_store.load_draft()["items"][0]["card"] == old, posted


@pytest.mark.parametrize("item", [None, "x", {}, {"card": None}, {"card": []}, {"card": {"type": ["echo_chamber"]}},
                                  {"card": {"type": {"a": 1}}}, {"card": {"id": "a"}}])
def test_a_malformed_draft_item_never_breaks_the_draft_page(tmp_path, monkeypatch, item):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    good = {"card": _echo(**_OLD), "note": ""}
    (tmp_path / "briefing_draft.json").write_text(json.dumps({"items": [item, good]}), encoding="utf-8")
    items = draft_store.draft_view()["items"]
    assert items[0] == item and items[1]["notes"] == [EARLIER_NEAR_IDENTICAL_CARD, EARLIER_SHARED_HOST]
    (tmp_path / "briefing_draft.json").write_text(json.dumps({"items": item}), encoding="utf-8")
    assert draft_store.draft_view()["items"] == item


def test_the_evidence_archive_of_a_saved_edition_says_which_cards_used_the_earlier_method():
    from datetime import date

    from src.bulletin.evidence import _readme
    from src.bulletin.period import Period

    period = Period("weekly", date(2026, 1, 1), date(2026, 1, 8), date(2025, 12, 1))

    def readme(*types) -> str:
        return _readme({"sections": [{"types": list(types)}, {"key": "no-cards"}]}, period, 3)

    new, rising = {"type": "echo_chamber", "cards": [_echo()]}, {"type": "rising", "cards": [_echo(**_OLD)]}
    assert "earlier" not in readme(new, rising)
    text = readme(new, rising, {"type": "echo_chamber", "cards": [_echo(**_OLD)] * 2})
    assert text.count(EARLIER_NEAR_IDENTICAL_CARD) == 1 == text.count(EARLIER_SHARED_HOST)
    assert "cannot be recomputed as they stand: echo chamber." in text


def test_a_saved_bulletin_with_a_type_that_is_not_text_still_prints():
    section = {"types": [{"type": ["echo_chamber"], "cards": [_echo(**_OLD)]}]}
    assert _cards_blocks(section, Translator("fr"))


def test_a_saved_bulletin_marks_the_cards_of_the_earlier_method_in_every_language():
    def printed(card: dict, lang: str, card_type: str = "echo_chamber") -> str:
        section = {"types": [{"type": card_type, "cards": [card]}]}
        return "\n".join(line for _g, _h, lines in _cards_blocks(section, Translator(lang)) for line in lines)

    assert "earlier" not in printed(_echo(), "en")
    assert "earlier" not in printed(_echo(**_OLD), "en", "rising")
    assert EARLIER_SHARED_HOST not in printed(_echo(near_identical_method=None), "en")
    langs = sorted(p.stem for p in (ROOT / "configs/bulletin_i18n").glob("*.json"))
    assert len(langs) == 11
    for lang in langs:
        text = printed(_echo(**_OLD), lang)
        for said in (EARLIER_NEAR_IDENTICAL_CARD, EARLIER_SHARED_HOST):
            translated = Translator(lang).t(said)
            assert translated != said and translated in text, lang


def test_an_edition_records_the_method_of_its_cards(monkeypatch):
    from datetime import date

    from src.briefing import registry
    from src.bulletin.cards import cards_by_type
    from src.bulletin.period import Period

    cards = [Card(type=t, title="t", summary="s", bucket="context", method="m", caveat="c") for t in ("echo_chamber", "rising")]
    monkeypatch.setattr(registry, "run_all_bounded", lambda *a, **k: (cards, {}))
    out = cards_by_type(None, Period("weekly", date(2026, 1, 1), date(2026, 1, 8), date(2025, 12, 1)))
    rows = {t["type"]: t["cards"][0] for t in out["types"]}
    assert rows["echo_chamber"]["near_identical_method"] == nd.NEAR_DUP_METHOD
    assert "near_identical_method" not in rows["rising"]


def test_the_desk_and_the_echo_card_mark_a_collapse_from_the_earlier_method(tmp_path, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    from src.api.main import app
    from src.briefing.producers import echo_chamber
    from src.database.models import Article, Base, Source
    from src.integrity.actors import corpus_actors
    from tests._app_engine import app_sqlite_engine

    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    engine = app_sqlite_engine(":memory:", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine, future=True)()
    now, text = datetime.now(UTC), " ".join(f"word{i}" for i in range(80))
    for i in range(4):
        src = Source(name=f"outlet{i}", domain=f"outlet{i}.example", country="zz")
        s.add(src)
        s.flush()
        s.add(Article(url=f"https://outlet{i}.example/x", canonical_url=f"https://outlet{i}.example/x", source_id=src.id,
                      title="One statement", content=text, hash=f"h{i}", language="en",
                      published_at=now - timedelta(minutes=i), created_at=now))
    s.commit()
    (actor,) = corpus_actors(s, days=7).actors
    (tmp_path / "integrity_collapse.json").write_text(
        json.dumps({"version": collapse.COLLAPSE_VERSION, "applied": [actor.signature, "gone"]}), encoding="utf-8")

    status = collapse.collapse_status(s, days=7)
    assert status["actors"][0]["applied"] and status["actors"][0]["applied_earlier_method"]
    assert status["applied_earlier_unmatched"] == 1
    (card,) = echo_chamber(s)
    assert collapse.EARLIER_METHOD_NOTE in card.summary and "host" not in card.summary

    # The page sends back the method the proposal named. One left open since before the update names none, a name the app
    # does not know is no better, and neither passes for a group found now.
    client = TestClient(app)
    for sent in ({}, {"near_identical_method": None}, {"near_identical_method": "made-up"}):
        assert client.post("/api/integrity/collapse/apply", json={"signature": actor.signature, **sent}).status_code == 200
        assert actor.signature in collapse.applied_with_earlier_method()
    client.post("/api/integrity/collapse/apply",
                json={"signature": actor.signature, "near_identical_method": status["near_identical_method"]})
    collapse.revert_collapse("gone")
    status = collapse.collapse_status(s, days=7)
    assert status["actors"][0]["applied"] and not status["actors"][0]["applied_earlier_method"]
    assert status["applied_earlier_unmatched"] == 0
    (card,) = echo_chamber(s)
    assert collapse.EARLIER_METHOD_NOTE not in card.summary


def test_the_pages_show_the_marks():
    """The shipped functions, run in node: the draft panel and the source-integrity desk."""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    out = subprocess.run(["node", str(ROOT / "tests/near_dup_marks_node_test.js")],
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
