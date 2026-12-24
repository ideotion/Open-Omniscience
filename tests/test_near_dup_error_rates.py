"""The near-identical-text estimate is as accurate as the app says, and what the earlier method made is marked.

Audit finding, 2026-12-24: the hash family used until 0.6.0 hardly mixed (one shingle decided about half of the 128 slots),
so an estimate could be off by 0.5: articles sharing one passage were joined and real copies were missed. The statistical
tests pin the table in USER_MANUAL.md; they are deterministic (seeded). Then: a claim trail bundle and an applied collapse
from the earlier method say so, and the briefing never serves a cached card built on it.
"""

from __future__ import annotations

import base64
import json
import statistics
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from random import Random

import pytest

import src.signals.near_dup as nd
from src.analytics import claim_bundle as cb
from src.briefing import service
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
])
def test_the_manifest_says_which_method(manifest, status):
    got = cb._near_identical(manifest)
    assert got["near_identical"] == status
    assert bool(got["notes"]) is (status != "this_version")


def test_an_altered_bundle_says_nothing_about_its_method():
    res = cb.verify_trail_bundle(b"not a zip")
    assert res["verified"] is False and res["near_identical"] is None and res["notes"] == []


def test_a_collapse_from_the_earlier_method_is_kept_flagged_and_confirmed_by_applying_it_again(tmp_path, monkeypatch):
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    f = tmp_path / "integrity_collapse.json"
    f.write_text(json.dumps({"version": collapse.COLLAPSE_VERSION, "applied": ["old1", "old2"]}), encoding="utf-8")
    assert collapse.applied_signatures() == {"old1", "old2"} == collapse.applied_with_earlier_method()
    collapse.apply_collapse("new")
    assert collapse.applied_with_earlier_method() == {"old1", "old2"}  # another save forgets nothing
    collapse.apply_collapse("old1")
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
    cards = [{"type": t, "id": t} for t in (*sorted(service._NEAR_IDENTICAL_CARD_TYPES), "rising")]
    payload = {"version": "oo-briefing-cache-3", "generated_at": "2026-01-01T00:00:00+00:00", "cards": cards}
    service._cache_path().write_text(json.dumps(payload), encoding="utf-8")
    assert [c["type"] for c in service._read_cache()["cards"]] == ["rising"]
    service._cache_path().write_text(json.dumps({**payload, "version": service.CACHE_VERSION}), encoding="utf-8")
    assert len(service._read_cache()["cards"]) == len(cards)
