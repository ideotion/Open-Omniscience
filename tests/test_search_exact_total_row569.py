"""Row 569: 557's exact-total rule on the analysis tabs, the synthesis and simple mode.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A query corpus for the analysis tabs (``_resolve_corpus``, ``shared_only=True``) and the synthesis (``search_ids``) is read
from the main file alone. While segment files exist their matches are left out, yet ``total_exact`` was "not capped" alone.
Now ``total_exact`` is False then too, ``segments_not_covered`` counts the files left out, ``candidate_cap`` is named only
when the cap is the reason, and simple mode says the reason beside its ◐ mark. An explicit article set stays exact.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

import src.database.segment_search as segsearch
from src.api.insights import total_flags
from tests.js_source_helper import function_source, read_static
from tests.test_analysis_total_cap_row511 import _TOTAL_ROUTES, CAP, client  # noqa: F401  (the fixture)


def _two_segments(monkeypatch):
    # Ranges no test id reaches; the routes still main-only name them as files left out.
    segs = [SimpleNamespace(seg_no=n, id_lo=10**9 * n, id_hi=10**9 * n + 9, generation=1) for n in (1, 2)]
    monkeypatch.setattr(segsearch, "active", lambda: SimpleNamespace(segments=segs))


# R826 stage 4f part 3: these routes read every corpus file now (tests/test_segment_insights_4f.py); the rest still read
# the main file alone and say how many files they left out.
_EVERY_FILE = {"/api/insights/corpus-keywords", "/api/insights/corpus-www", "/api/insights/corpus-sentiment",
               "/api/insights/corpus-sources", "/api/insights/corpus-source-language-facets"}
_MAIN_ONLY_ROUTES = [r for r in _TOTAL_ROUTES if r[0] not in _EVERY_FILE]


def test_the_every_file_routes_are_routes_this_file_knows():
    assert _EVERY_FILE.issubset(r for r, _k in _TOTAL_ROUTES) and _MAIN_ONLY_ROUTES


# --- total_flags -------------------------------------------------------------------------------------------------------


def test_total_flags_without_segments_or_cap_is_exact():
    assert total_flags({}) == {"total_exact": True}
    assert total_flags(None) == {"total_exact": True}


def test_total_flags_past_the_cap_names_the_cap():
    assert total_flags({"cap": 5}) == {"total_exact": False, "candidate_cap": 5}


def test_total_flags_with_segment_files_left_out_is_a_lower_bound_without_a_cap():
    # Before: {"segments_not_covered": 2} was truthy, so the cap was named though nothing was capped (KeyError on "cap").
    assert total_flags({"segments_not_covered": 2}) == {"total_exact": False, "segments_not_covered": 2}


# --- the analysis routes ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("route", "key"), _MAIN_ONLY_ROUTES)
def test_a_query_set_while_segment_files_exist_is_a_lower_bound(client, monkeypatch, route, key):  # noqa: F811
    _two_segments(monkeypatch)
    d = client.get(route, params={"query": "exact"}).json()
    assert d[key] == CAP
    assert d["total_exact"] is False and d["segments_not_covered"] == 2 and "candidate_cap" not in d


@pytest.mark.parametrize(("route", "key"), _MAIN_ONLY_ROUTES)
def test_a_memoised_id_resolution_still_names_segment_files_registered_after_it(client, monkeypatch, route, key):  # noqa: F811
    assert client.get(route, params={"query": "exact"}).json()["total_exact"] is True
    _two_segments(monkeypatch)
    d = client.get(route, params={"query": "exact"}).json()
    assert d["total_exact"] is False and d["segments_not_covered"] == 2


@pytest.mark.parametrize(("route", "key"), _TOTAL_ROUTES)
def test_an_explicit_article_set_stays_exact_while_segment_files_exist(client, monkeypatch, route, key):  # noqa: F811
    _two_segments(monkeypatch)
    d = client.get(route, params={"article_ids": "1,2,3"}).json()
    assert d["total_exact"] is True and "segments_not_covered" not in d


# --- the synthesis ------------------------------------------------------------------------------------------------------


def _synth(client, monkeypatch, body):  # noqa: F811
    from src.api.llm import get_llm_client, get_llm_client_with_name
    from src.api.main import app
    from src.llm.ollama import GenerationResult

    class _Fake:
        base_url = "http://127.0.0.1:11434"

        def is_available(self):
            return True

        def list_installed(self):
            return ["llama3.2:3b"]

        def generate(self, prompt, *, model="llama3.2:3b", system=None, options=None, keep_alive=None):
            return GenerationResult(model=model, text="FAKE")

    fake = _Fake()
    app.dependency_overrides[get_llm_client] = lambda: fake
    app.dependency_overrides[get_llm_client_with_name] = lambda: ("ollama", fake)
    r = client.post("/api/llm/synthesize", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_the_synthesis_of_a_query_while_segment_files_exist_is_a_lower_bound(client, monkeypatch):  # noqa: F811
    _two_segments(monkeypatch)
    d = _synth(client, monkeypatch, {"query": "exact"})
    assert d["total_matched"] == CAP
    assert d["total_exact"] is False and d["segments_not_covered"] == 2 and "candidate_cap" not in d


def test_the_synthesis_of_a_query_without_segment_files_stays_exact(client, monkeypatch):  # noqa: F811
    d = _synth(client, monkeypatch, {"query": "exact"})
    assert d["total_exact"] is True and "segments_not_covered" not in d and "candidate_cap" not in d


def test_the_synthesis_of_an_explicit_set_stays_exact_while_segment_files_exist(client, monkeypatch):  # noqa: F811
    _two_segments(monkeypatch)
    d = _synth(client, monkeypatch, {"article_ids": [1, 2]})
    assert d["total_exact"] is True and "segments_not_covered" not in d


# --- simple mode --------------------------------------------------------------------------------------------------------


def _seg_reason(d: dict) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    js = read_static("simple/simple.js")
    prog = (
        "const fmtInt = (x) => String(x);\n"
        "const t = (s, v) => s.replace(/\\{(\\w+)\\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m));\n"
        + function_source(js, "segReason")
        + f"\nprocess.stdout.write(JSON.stringify(segReason({json.dumps(d)})));\n"
    )
    return json.loads(subprocess.run([node, "-e", prog], capture_output=True, text=True, encoding="utf-8", check=True).stdout)


NOT_COVERED = "This kind of search does not cover the other parts of your corpus yet."


def test_simple_mode_reason_names_the_unread_files_first():
    assert _seg_reason({"segments_unread": 1, "segments": {"total": 3}}) == "1 of 4 corpus files could not be searched."


def test_simple_mode_reason_names_the_files_this_kind_of_search_does_not_reach():
    assert _seg_reason({"segments_not_covered": 2}) == NOT_COVERED
    assert _seg_reason({"segments": {"total": 2, "not_covered": 2}}) == NOT_COVERED


def test_simple_mode_reason_is_empty_when_every_file_was_read():
    assert _seg_reason({"total_exact": True}) == ""
    assert _seg_reason({"segments": {"total": 2, "not_covered": 0}, "segments_unread": 0}) == ""
    assert _seg_reason(None) == ""


def test_simple_mode_says_the_reason_on_every_surface_that_says_at_least():
    js = read_static("simple/simple.js")
    # The article count: the ◐ mark and the reason behind ⓘ.
    # Only beside "At least N": a total the server calls exact never carries a partial mark.
    assert 'r.data.total_exact === false && segReason(r.data) ? html`<${Mark} kind="partial"/><${Details}' in js
    assert 'id="s-seg-reason"' in js
    # At a glance: the mark and the reason.
    assert "|| srcCapped || segReason(www) ?" in js and "segReason(www) ? html`<p class=\"s-caveat\">" in js
    # The language counts: the mark and the reason.
    assert "|| segReason(lr.data)))" in js and "segReason(lr.data) ? html`<p class=\"s-caveat\">" in js
