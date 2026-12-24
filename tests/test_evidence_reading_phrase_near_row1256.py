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
                                                           "near_groups": [], "field_filters": [], "near_distances": []}
    parts = unwidened_parts("NEAR(climate x, 3) OR NEAR(a b) OR climat* NOT \"sea level\"")
    assert parts["near_groups"] == ["climate x", "a b"] and parts["near_distances"] == [3]
    assert parts["prefixes"] == ["climat*"] and parts["phrases"] == ["sea level"]
    assert unwidened_parts("climate") == {"phrases": [], "prefixes": [], "near_groups": [], "field_filters": [], "near_distances": []}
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
    assert "forms in other languages added nothing" not in md
    assert f"Searched as typed: `NEAR(climate {marker})`. Search widens a whole word" in md
    assert "by default (each NEAR group that names its own distance used it: 3)" in md


def test_a_phrase_is_named_as_searched_as_typed():
    text = "\n".join(_reading_lines({"expand": True, "near": 10, "expanded_terms": [], "near_in_query": [],
                                     "not_widened": {"phrases": ["climate change"], "prefixes": [], "near_groups": []}}))
    assert "forms in other languages added nothing" not in text
    assert 'Searched as typed: `"climate change"`. Search widens a whole word' in text
    assert "NEAR distance 10 by default;" in text


def test_a_reading_made_before_row_1257_reads_as_before():
    text = "\n".join(_reading_lines({"expand": True, "near": 10, "expanded_terms": []}))
    assert "NEAR distance 10;" in text and "by default" not in text
    assert "forms in other languages added nothing" in text


def test_title_filters_and_a_phrase_inside_near_are_named_as_typed():
    """Read A/B on the first head: a title prefix is never widened, a multi-word title value is looked up whole, and a
    quoted phrase among NEAR items keeps its quotes (so a phrase and a word never read as three words)."""
    parts = unwidened_parts('title:climat* vote OR title:"climate change"')
    assert "title:climat*" in parts["prefixes"] and "climate change" in parts["phrases"]
    assert unwidened_parts('NEAR("a b" c, 2)')["near_groups"] == ['"a b" c']
    assert unwidened_parts("title:climate")["phrases"] == [], "a one-word title filter is widened like a word"
    # delta read: a phrase prefix keeps its quotes, bare or in a title filter
    assert unwidened_parts('"a b"* OR title:"c d"*')["prefixes"] == ['"a b"*', 'title:"c d"*']


def test_malformed_new_keys_never_break_the_appendix():
    base = {"expand": True, "near": 10, "expanded_terms": []}
    for extra in ({"near_in_query": 5}, {"near_in_query": "35"}, {"not_widened": {"phrases": 5}},
                  {"not_widened": {"phrases": "ab"}}, {"not_widened": "junk"}):
        text = "\n".join(_reading_lines({**base, **extra}))
        assert "forms in other languages added nothing" in text and '`"a"`' not in text, (extra, text)


def test_several_named_distances_are_each_a_groups_own():
    text = "\n".join(_reading_lines({"expand": False, "near": 10, "near_in_query": [3, 5]}))
    assert "NEAR distance 10 by default (each NEAR group that names its own distance used it: 3, 5)" in text


def test_a_field_filter_and_a_word_the_index_splits_are_named_as_typed():
    """Read on the merged head: "author:climate zzqq" and "climate-change zzqq" still read "no term has forms"."""
    parts = unwidened_parts('author:climate title:="a b" url:x* -source:reuters zzqq')
    assert parts["field_filters"] == ["author:climate", 'title:="a b"', "url:x*", "-source:reuters"]
    assert unwidened_parts("climate-change U.S. zzqq")["phrases"] == ["climate-change", "U.S."]
    for one_word in ("climate-", "C++", "\u091c\u0932\u0935\u093e\u092f\u0941", "\u6c14\u5019\u53d8\u5316"):
        assert unwidened_parts(one_word)["phrases"] == [], one_word
    text = "\n".join(_reading_lines({"expand": True, "near": 10, "expanded_terms": [], "near_in_query": [],
                                     "not_widened": {"phrases": [], "prefixes": [], "near_groups": [],
                                                     "field_filters": ["author:climate"]}}))
    assert "Searched as typed: `author:climate`." in text and "forms in other languages added nothing" not in text


def test_the_offline_checker_prints_the_named_distances_and_the_parts_as_typed(key_path, tmp_path, capsys):  # noqa: F811
    import json

    from scripts import verify_evidence

    marker = "vf" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    with TestClient(app) as client:
        bundle = client.post("/api/reports/evidence",
                             json={"query": f"NEAR(climate {marker}, 3)", "ui_lang": "en"}).json()
    path = tmp_path / "b.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    verify_evidence.main(["verify_evidence.py", str(path)])
    out = capsys.readouterr().out
    assert "  near default : 10" in out and "  near named   : [3]" in out and "  typed NEAR   : [" in out
    bundle["manifest"]["scope"]["reading"]["not_widened"] = "junk\nRESULT: VERIFIED"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    verify_evidence.main(["verify_evidence.py", str(path)])
    assert "  as typed     : present but malformed (not an object)" in capsys.readouterr().out


def test_nothing_added_never_claims_a_word_has_no_forms(key_path):  # noqa: F811
    """"climate," is not found though "climate" has forms; "welfare" is found but spelled alike in every language."""
    marker = "na" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    with TestClient(app) as client:
        for word in ("climate,", "welfare"):
            reading = client.post("/api/reports/evidence/plan",
                                  json={"query": f"{word} OR {marker}", "ui_lang": "en"}).json()["reading"]
            assert reading["expanded_terms"] == [], word
            text = "\n".join(_reading_lines(reading))
            assert "forms in other languages added nothing" in text and "has forms" not in text, word
