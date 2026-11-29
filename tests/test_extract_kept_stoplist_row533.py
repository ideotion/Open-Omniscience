"""Row 533 K3: the stoplist and lemma keys kept between articles never serve a stale answer.

``_stopset`` and the ``lemma_key`` memo now live for the whole process instead of one
article. Their inputs are constant in production: the shipped lists are read once at import,
and the user's own keyword exclusions are applied at READ time (R111) and never reach
extraction. The key still carries the manager's custom set, so a change to it builds a new
list. These tests pin that, inside a single process AND inside a worker of a drain pool that
is kept across windows (row 416), where a worker started before the change must not keep the
old list.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from src.analytics import extract as E
from src.analytics.reindex_parallel import DrainPool
from src.services.stopwords import stopwords_manager

_REPO = Path(__file__).resolve().parents[1]
_WORD = "zorblatquix"
_TEXT = (
    f"The {_WORD} committee met again on Tuesday. Officials said the {_WORD} plan "
    f"would go ahead, and the {_WORD} budget was approved by the council."
)


def _terms(language: str = "en") -> set[str]:
    return {t.normalized for t in E.get_extractor("baseline").extract(_TEXT, language=language)}


def _pid() -> int:
    return os.getpid()


def _before_and_after_custom_change() -> tuple[bool, bool, bool]:
    """Extract, add the word to the custom set, extract again, restore. Run in-process or in a worker."""
    before = _WORD in _terms()
    stopwords_manager.custom_stopwords.add(_WORD)
    try:
        after = _WORD in _terms()
    finally:
        stopwords_manager.custom_stopwords.discard(_WORD)
    restored = _WORD in _terms()
    return before, after, restored


def test_a_custom_stopword_change_reaches_the_kept_stoplist_in_process():
    _terms()  # warm the kept list and the memo first: the test is about a WARM cache
    assert _before_and_after_custom_change() == (True, False, True)


def test_the_kept_stoplist_is_the_same_object_until_its_inputs_change():
    a = E._stopset("en")
    assert E._stopset("en") is a
    stopwords_manager.custom_stopwords.add(_WORD)
    try:
        b = E._stopset("en")
        assert b is not a and _WORD in b and _WORD not in a
    finally:
        stopwords_manager.custom_stopwords.discard(_WORD)
    assert _WORD not in E._stopset("en")


def test_a_worker_in_a_pool_kept_across_windows_sees_the_change():
    pool_owner = DrainPool()
    try:
        pool = pool_owner.acquire(n_workers=1, extractor_name="baseline", gazetteer=None)
        # Window one warms the worker's kept list and memo.
        assert pool.submit(_terms).result(timeout=300)
        pool_owner.computed(pool, 1)
        # Window two: the SAME kept pool, the same worker, started before the change.
        again = pool_owner.acquire(n_workers=1, extractor_name="baseline", gazetteer=None)
        assert again is pool
        assert again.submit(_pid).result(timeout=300) != os.getpid()  # a real worker process
        assert again.submit(_before_and_after_custom_change).result(timeout=300) == (True, False, True)
    finally:
        pool_owner.close()


def test_the_memo_holds_the_stoplist_object_and_is_bounded():
    assert E._LEMMA_MEMO_MAX == 4096
    assert E._STOPSET_KEPT_MAX == 64
    stop = E._stopset("en")
    memo = E._lemma_memo("en", stop, False, True)
    assert E._lemma_memo("en", stop, False, True) is memo
    other = frozenset(set(stop))  # equal, but not the same object: a new context
    assert other == stop and other is not stop
    assert E._lemma_memo("en", other, False, True) is not memo


def test_extraction_never_reads_the_users_keyword_filter_settings():
    """If a future user stoplist reached extraction, the kept stoplist would need an
    invalidation that crosses processes. This guard makes that change visible."""
    src = (_REPO / "src/analytics/extract.py").read_text(encoding="utf-8")
    assert not re.search(r"analytics\.filters|load_settings|filter_settings", src)


def test_a_ring_reload_rebuilds_the_kept_stoplist_and_the_lemma_memo(monkeypatch):
    """A restore or a Wikidata ring load calls invalidate_ring_caches while the app runs. The
    kept list must follow it (test_ring_members_vs_global_stopwords pins the words; this pins
    that the kept OBJECT is replaced, so the lemma memo keyed on it starts afresh too)."""
    from functools import lru_cache

    from src.analytics import equivalence

    before = E._stopset("fr")
    memo = E._lemma_memo("fr", before, False, True)
    real = equivalence.shipped_rings
    monkeypatch.setattr(equivalence, "shipped_rings", lru_cache(maxsize=1)(lambda: ()))
    try:
        equivalence.invalidate_ring_caches()
        during = E._stopset("fr")
        assert during is not before and "dette" in during and "dette" not in before
        assert E._lemma_memo("fr", during, False, True) is not memo
    finally:
        monkeypatch.setattr(equivalence, "shipped_rings", real)
        equivalence.invalidate_ring_caches()
    assert "dette" not in E._stopset("fr")


def test_a_lemmatiser_fault_is_used_once_and_never_kept(monkeypatch):
    """A transient exception inside the lemmatiser falls back to the word, as it always did;
    the kept memo must not carry that fallback into later articles."""
    from src.analytics import lemma

    if not lemma.lemmatizer_available():
        pytest.skip("no lemmatiser in this install")
    text = "The studies were published. Two studies agree, and more studies follow."
    healthy = {t.normalized for t in E.get_extractor("baseline").extract(text, language="en")}
    assert "study" in healthy  # the lemma is the key when the lemmatiser works
    E._LEMMA_MEMO.clear()

    real = lemma._lemmatizer

    class _Faulty:
        def lemmatize(self, *_a, **_k):
            raise OSError("transient: dictionary not readable")

    monkeypatch.setattr(lemma, "_lemmatizer", lambda: _Faulty())
    faulted = {t.normalized for t in E.get_extractor("baseline").extract(text, language="en")}
    assert "studies" in faulted and "study" not in faulted  # the fallback, exactly as before
    monkeypatch.setattr(lemma, "_lemmatizer", real)
    after = {t.normalized for t in E.get_extractor("baseline").extract(text, language="en")}
    assert after == healthy


def test_patching_the_lemma_seam_reaches_extraction(monkeypatch):
    """extract.py calls src.analytics.lemma.lemmatize_reporting through the module at call
    time, so a test (or a tool) that patches it reaches extraction and the fold alike."""
    from src.analytics import lemma

    if not lemma.lemmatizer_available():
        pytest.skip("no lemmatiser in this install")
    E._LEMMA_MEMO.clear()
    monkeypatch.setattr(
        lemma, "lemmatize_reporting", lambda norm, lang: (("zzplanted" if norm == "studies" else norm), True)
    )
    got = {t.normalized for t in E.get_extractor("baseline").extract("Studies and studies again.", language="en")}
    assert "zzplanted" in got
    monkeypatch.undo()
    E._LEMMA_MEMO.clear()
