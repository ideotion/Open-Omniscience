"""Row 1065 (audit D5-4): a text's MinHash signature is computed once per process.

Home's first load clustered two overlapping sets of recent articles, and each cache expiry clustered them again; the
pure-Python shingling was nearly all of the cost. The cache may only skip work, never change an answer.
"""

from __future__ import annotations

import random

import pytest

from src.signals import near_dup as nd


@pytest.fixture(autouse=True)
def _fresh():
    nd._memo.clear()
    nd._sig_cache.clear()
    yield
    nd._memo.clear()
    nd._sig_cache.clear()


def _docs(n: int, seed: int = 3) -> dict[str, str]:
    rng = random.Random(seed)
    vocab = [f"w{i}" for i in range(500)]
    base = " ".join(rng.choice(vocab) for _ in range(200))
    out = {f"d{i}": " ".join(rng.choice(vocab) for _ in range(150)) for i in range(n)}
    out["copy-a"], out["copy-b"] = base, base + " one more"
    return out


def test_the_cached_signature_is_the_signature():
    text = "The minister said on Monday that the budget would be published next week."
    assert nd.cached_signature(text) == nd.minhash_signature(nd.shingles(text))
    assert nd.cached_signature(text) == nd.minhash_signature(nd.shingles(text))  # the hit, too
    assert nd.cached_signature(text, 64, seed=5) == nd.minhash_signature(nd.shingles(text), 64, seed=5)


def test_an_overlapping_second_set_shingles_only_the_new_texts(monkeypatch):
    docs = _docs(30)
    nd.near_duplicate_clusters(docs)
    calls: list[str] = []
    real = nd.shingles
    monkeypatch.setattr(nd, "shingles", lambda text, k=5: (calls.append(text), real(text, k))[1])
    sub = {k: v for k, v in list(docs.items())[5:]}
    sub["new"] = "a text the first pass never saw " * 3
    nd.near_duplicate_clusters(sub)
    assert calls == [sub["new"]]


def test_the_clusters_are_the_same_with_and_without_the_cache():
    docs = _docs(40)
    warm = nd.near_duplicate_clusters(docs)
    nd._memo.clear()
    again = nd.near_duplicate_clusters(docs)
    nd._memo.clear()
    nd._sig_cache.clear()
    cold = nd.near_duplicate_clusters(docs)
    assert [c.members for c in warm.clusters] == [c.members for c in again.clusters] == [c.members for c in cold.clusters]
    assert ["copy-a", "copy-b"] in [c.members for c in cold.clusters]


def test_the_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(nd, "_SIG_CACHE_MAX", 5)
    for i in range(12):
        nd.cached_signature(f"text number {i} with a few words")
    assert len(nd._sig_cache) == 5
    assert all(len(v) == 128 for v in nd._sig_cache.values())
