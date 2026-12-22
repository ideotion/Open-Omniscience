"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Rows 1256/1257 (flip audit 12-22, F-3/F-4): for a phrase or NEAR query the evidence review and the methods appendix said
no word of the query had forms in other languages ("climate" has eight; Search just never widens inside a phrase or a
NEAR group), and the appendix printed the default NEAR distance where the query named its own. The article set was
right; only the words were wrong. The reading now records what expansion never widens and each NEAR distance the query
names, and both surfaces say so.
"""

from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from src.api.main import app
from src.database.fts import unwidened_parts
from src.reporting.methods import _reading_lines
from tests.test_evidence_search_reading_row1214 import _WORDS, _search_total, _seed, key_path  # noqa: F401


def test_the_parser_names_what_expansion_never_widens_and_each_near_distance():
    assert unwidened_parts('"climate change" policy') == {"phrases": ["climate change"], "prefixes": [],
                                                           "near_groups": [], "near_distances": []}
    parts = unwidened_parts("NEAR(climate x, 3) OR NEAR(a b) OR climat* NOT \"sea level\"")
    assert parts["near_groups"] == ["climate x", "a b"] and parts["near_distances"] == [3]
    assert parts["prefixes"] == ["climat*"] and parts["phrases"] == ["sea level"]
    assert unwidened_parts("climate") == {"phrases": [], "prefixes": [], "near_groups": [], "near_distances": []}
    assert unwidened_parts("NEAR(a b, 5000)")["near_distances"] == [1000], "as rendered: clamped to its bound"
    assert unwidened_parts("(((") == unwidened_parts(None), "a query that does not parse names nothing"


def test_a_near_query_is_never_said_to_have_no_forms_and_its_distance_is_stated(key_path):  # noqa: F811
    marker = "nr" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"NEAR(climate {marker}, 3)"
    with TestClient(app) as client:
        shown = _search_total(client, query, ui_lang="en")
        plan = client.post("/api/reports/evidence/plan", json={"query": query, "ui_lang": "en"}).json()
        assert plan["articles"] == shown
        reading = plan["reading"]
        assert reading["not_widened"]["near_groups"] == [f"climate {marker}"] and reading["near_in_query"] == [3]
        bundle = client.post("/api/reports/evidence", json={"query": query, "ui_lang": "en"}).json()
        assert bundle["manifest"]["scope"]["reading"] == reading, "the signed record is what the review showed"
        md = client.post("/api/reports/methods", json={"query": query, "ui_lang": "en"}).json()["markdown"]
    assert "No term of the query has forms in other languages" not in md
    assert f"never inside a phrase, a prefix or a NEAR group: `NEAR(climate {marker})`" in md
    assert "by default (a NEAR group with its own distance used it: 3)" in md


def test_a_phrase_is_named_as_searched_as_typed():
    text = "\n".join(_reading_lines({"expand": True, "near": 10, "expanded_terms": [], "near_in_query": [],
                                     "not_widened": {"phrases": ["climate change"], "prefixes": [], "near_groups": []}}))
    assert "No term of the query has forms" not in text
    assert 'never inside a phrase, a prefix or a NEAR group: `"climate change"`' in text
    assert "NEAR distance 10 by default;" in text


def test_a_reading_made_before_row_1257_reads_as_before():
    text = "\n".join(_reading_lines({"expand": True, "near": 10, "expanded_terms": []}))
    assert "NEAR distance 10;" in text and "by default" not in text
    assert "No term of the query has forms in other languages" in text
