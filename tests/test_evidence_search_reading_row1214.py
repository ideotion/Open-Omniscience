"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1214 (R1099, R1101): Search reads a query across languages by default (cross-language expansion), but a signed
evidence bundle and a methods appendix made from the same search used the literal query only, while saying the file
held "every article the query matched" (audit 12-19 M-1: Search 9, file 3, "complete").

Now the export, its review and the appendix take the article set Search showed: the request carries Search's reading
(expansion and its cap, the reader's language, sense choices, exact mode, NEAR), the scope is read through the same
hook, the signed manifest records the reading (expansion on or off, the forms added and their languages), the 100,000
cap and its exact-count refusal apply to the expanded set, and a save whose set changed since the review is refused.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.database.models import Article, Source
from src.database.session import init_db, session_scope
from src.reporting import evidence as ev
from src.reporting import evidence_scope
from tests.js_source_helper import function_body

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    return p


def _seed(marker: str, words: list[tuple[str, str]]) -> list[int]:
    init_db()
    ids: list[int] = []
    with session_scope() as s:
        domain = f"reading-{uuid.uuid4().hex[:8]}.example"
        src = Source(name=f"Reading {domain}", domain=domain, language="en")
        s.add(src)
        s.flush()
        for i, (lang, word) in enumerate(words):
            a = Article(url=f"https://{domain}/a/{i}", canonical_url=f"https://{domain}/a/{i}", source_id=src.id,
                        title=f"{word} {marker} {i}", content=f"{word} {marker} body {i} " * 4, language=lang,
                        hash=uuid.uuid4().hex + uuid.uuid4().hex)
            s.add(a)
            s.flush()
            ids.append(a.id)
    return ids


_WORDS = [("en", "climate")] * 3 + [("fr", "climat")] * 3 + [("de", "Klima")] * 3


def _search_total(client, query: str, **params) -> int:
    r = client.get("/api/articles", params={"query": query, "limit": 100, **params})
    assert r.status_code == 200, r.text
    return int(r.json()["total"])


def test_the_file_holds_the_set_search_showed_with_other_languages(key_path):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        shown = _search_total(client, query, ui_lang="en")
        assert shown == 9, "Search adds the French and German forms"
        plan = client.post("/api/reports/evidence/plan", json={"query": query, "ui_lang": "en"}).json()
        assert plan["articles"] == shown
        reading = plan["reading"]
        assert reading["expand"] is True and reading["exact"] is False
        term = next(t for t in reading["expanded_terms"] if t["term"] == "climate")
        assert "climat" in term["languages"].get("fr", []) and "klima" in term["languages"].get("de", [])
        bundle = client.post("/api/reports/evidence", json={"query": query, "ui_lang": "en"}).json()
        scope = bundle["manifest"]["scope"]
        assert scope["match_count"] == shown and len(bundle["manifest"]["items"]) == shown
        assert scope["reading"] == reading, "the signed record is what the review showed"
        assert client.post("/api/reports/evidence/verify", json={"bundle": bundle}).json()["verified"] is True
        md = client.post("/api/reports/methods", json={"query": query, "ui_lang": "en"}).json()
        assert md["article_count"] == shown
        assert "**Read as Search reads it:** cross-language expansion on" in md["markdown"]
        assert "`climate` also searched as" in md["markdown"] and "`climat`" in md["markdown"]


@pytest.mark.parametrize("params", [{"expand": False}, {"exact": True}])
def test_expansion_off_or_exact_reads_only_the_words_as_typed(key_path, params):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        shown = _search_total(client, query, **{k: str(v).lower() for k, v in params.items()})
        assert shown == 3
        plan = client.post("/api/reports/evidence/plan", json={"query": query, **params}).json()
        assert plan["articles"] == shown and plan["reading"]["expand"] is False
        assert plan["reading"]["expanded_terms"] == []
        md = client.post("/api/reports/methods", json={"query": query, **params}).json()["markdown"]
        assert "cross-language expansion off" in md


def test_the_cap_and_its_exact_count_apply_to_the_expanded_set(key_path, monkeypatch):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 5)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": f"climate AND {marker}"})
        assert r.status_code == 413 and r.json()["detail"]["matching"] == 9, r.text
        ok = client.post("/api/reports/evidence/plan", json={"query": f"climate AND {marker}", "expand": False})
        assert ok.status_code == 200 and ok.json()["articles"] == 3
    assert not key_path.exists()


def test_a_save_whose_search_changed_since_the_review_is_refused(key_path):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": query}).json()
        expected = {"articles": plan["articles"], "left_out": plan["left_out"], "ids_sha256": plan["ids_sha256"]}
        _seed(marker, [("de", "Klima")])  # a new German match lands between the review and the save
        r = client.post("/api/reports/evidence", json={"query": query, "expected": expected})
        assert r.status_code == 409 and r.json()["detail"] == evidence_scope.SEARCH_CHANGED_SINCE_REVIEW, r.text
        assert not key_path.exists(), "a refused save makes no key"
        plan2 = client.post("/api/reports/evidence/plan", json={"query": query}).json()
        expected2 = {"articles": plan2["articles"], "left_out": plan2["left_out"], "ids_sha256": plan2["ids_sha256"]}
        ok = client.post("/api/reports/evidence", json={"query": query, "expected": expected2})
        assert ok.status_code == 200 and len(ok.json()["manifest"]["items"]) == 10


def test_the_export_buttons_send_searchs_reading_and_the_save_its_review():
    tools = (_ROOT / "src" / "static" / "app-ai-tools.js").read_text(encoding="utf-8")
    reading = function_body(tools, "_reportReading")
    for k in ("expand", "literal_cap", "ui_lang", "sense", "exact", "near", "_anApplyLens"):
        assert k in reading, k
    scope = function_body(tools, "_reportScope")
    assert scope.count("_reportReading(") == 2 and "searchParams()" in scope
    evjs = (_ROOT / "src" / "static" / "app-evidence.js").read_text(encoding="utf-8")
    assert "scope.query" in function_body(evjs, "evidenceSaveBody")
    assert "refused: the library changed since the review" in function_body(evjs, "_evListChanged")
    assert "evidenceReadingHtml(plan, t, tf)" in evjs


def test_a_field_only_query_with_a_negation_holds_the_set_search_browses(key_path):
    """Read A: ``source:x NOT climate`` has no positive text part; Search lists it as a browse, so the file does too."""
    marker = "rd" + uuid.uuid4().hex[:10]
    # the German "Klima" article: Search's browse does not widen the exclusion, so it lists it, and so does the file
    ids = _seed(marker, [("en", "climate")] * 2 + [("en", "harbour")] * 4 + [("de", "Klima")])
    with session_scope() as s:
        domain = s.get(Source, s.get(Article, ids[0]).source_id).domain
    query = f"source:{domain.split('.')[0]} NOT climate"
    with TestClient(app) as client:
        shown = _search_total(client, query, ui_lang="en")
        plan = client.post("/api/reports/evidence/plan", json={"query": query, "ui_lang": "en"}).json()
        methods = client.post("/api/reports/methods", json={"query": query, "ui_lang": "en"}).json()
    assert shown == 5
    assert plan["articles"] == 5 and methods["article_count"] == 5
    assert plan["reading"]["field_only"] is True and plan["reading"]["expand"] is False
    assert "field filters only: Search widens no word" in methods["markdown"]
    assert "No term of the query, as typed, was found" not in methods["markdown"]


def test_a_field_only_query_past_the_cap_is_refused_with_its_count(key_path, monkeypatch):
    marker = "rd" + uuid.uuid4().hex[:10]
    ids = _seed(marker, [("en", "harbour")] * 4)
    with session_scope() as s:
        domain = s.get(Source, s.get(Article, ids[0]).source_id).domain
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 3)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence/plan", json={"query": f"source:{domain.split('.')[0]} NOT climate"})
    assert r.status_code == 413 and r.json()["detail"]["matching"] == 4


def test_only_applied_sense_choices_are_recorded_as_used(key_path):
    """Sec 1 / read B: a sense choice that names a concept the word does not belong to is not used by Search, so the
    signed reading does not list it among the senses used; it is named apart, and malformed choices are not recorded."""
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    query = f"climate AND {marker}"
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan",
                           json={"query": query, "ui_lang": "en", "sense": ["climate:no-such-ring", ":::", "x"]}).json()
    reading = plan["reading"]
    assert plan["articles"] == 9
    assert reading["senses"] == []
    assert reading["senses_not_applied"] == ["climate:no-such-ring"]
    assert reading["forms_per_term"] == 40


def test_a_regional_reader_language_is_accepted_as_search_accepts_it(key_path):
    marker = "rd" + uuid.uuid4().hex[:10]
    _seed(marker, _WORDS)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence/plan", json={"query": f"climate AND {marker}", "ui_lang": "zh-Hans-CN"})
    assert r.status_code == 200, r.text


def test_the_verifier_says_a_malformed_reading_and_still_gives_its_verdict(tmp_path):
    import json
    import subprocess
    import sys

    bundle = {"manifest": {"scope": {"query": "q", "complete": True, "match_count": 0,
                                     "reading": {"expand": True, "expanded_terms": 5}}, "items": []},
              "signature": "00", "public_key": "00"}
    p = tmp_path / "b.json"
    p.write_text(json.dumps(bundle), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                          capture_output=True, text=True, encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in proc.stderr, proc.stderr
    assert "present but malformed (not a list)" in proc.stdout
    assert "VERIFIED" in proc.stdout and proc.returncode != 0


def test_a_single_letter_is_recorded_as_such_never_as_several_meanings(key_path):
    """Round 2 read B: a lone letter is not widened for its length; the record and the appendix never call it a word of
    several meanings (Search says nothing of it)."""
    from src.api.main import _query_expander
    from src.api.reporting import MethodsRequest, _reading_record

    req = MethodsRequest(query="d climate", ui_lang="en")
    expander = _query_expander(req.query, enabled=True, ui_lang="en", senses=None, cap=-1)
    from src.database.fts import search_total

    init_db()
    with session_scope() as db:
        search_total(db, "d climate", expand=expander)
    reading = _reading_record(req, expander, 5)
    assert "d" not in reading["not_expanded_several_senses"]
    assert reading["not_expanded_single_letter"] == ["d"]
    from src.reporting.methods import _reading_lines

    text = "\n".join(_reading_lines(reading))
    assert "`d` not expanded: a single letter of an alphabet is never widened" in text
    assert "several concepts" not in text.split("`d`")[1].split("\n")[0]


def test_a_long_hex_field_is_cut_so_it_cannot_push_a_fake_verdict():
    from src.reporting.console_text import console_field

    assert console_field("a" * 400) == "a" * 400, "a key or a hash is shown whole"
    assert "more characters" in console_field("a" * 400, whole_hex=False), "a word or a query is cut like any field"



_FORGED = "VERIFIED       : True  (signature valid)"


@pytest.mark.parametrize("scope", [
    {"query": "q" * 55, "match_count": _FORGED},
    {"query": "q", "match_count": "a" * 115, "complete": _FORGED},
    {"query": "q", "match_count": 0, "complete": True, "reading": {"expand": True, "exact": "f" * 181, "near": _FORGED}},
    {"query": "q", "match_count": 0, "complete": True,
     "reading": {"expand": True, "expanded_terms": [{"term": "t" * 57, "languages": {_FORGED + "'": 1}}]}},
    {"query": "0" * 300 + _FORGED, "match_count": 0},
    {"query": "中" * 31 + "x" + _FORGED, "match_count": 0},  # round 4: wide characters take two columns
    {"query": "q", "match_count": 0, "complete": True,
     "reading": {"expand": True, "expanded_terms": [{"term": "a" + "あ" * 31 + _FORGED, "languages": {}}]}},
    {"query": "q", "match_count": 0, "case_name": "中" * 31 + "x" + _FORGED},
    # round 5: characters printed as their escape take the escape's columns, whatever their East Asian width
    {"query": "q", "match_count": 0, "case_name": "\ue000" * 10 + "xxx" + _FORGED},
    {"query": "\u00ad" * 11 + "x" * 19 + _FORGED, "match_count": 0},
    {"query": "q", "match_count": 0, "case_name": "\U0002a6e0" * 6 + "x" * 3 + _FORGED},
    {"query": "q", "match_count": 0, "case_name": "\U000f0000" * 6 + "x" * 3 + _FORGED},
    {"query": "\U0001f1e6" * 22 + "x" * 19 + _FORGED, "match_count": 0},
    # round 6: symbols some terminals draw wide though this Unicode version calls them narrow
    {"query": "q", "match_count": 0, "case_name": "\u4dc0" * 31 + "x" + _FORGED},
    {"query": "q", "match_count": 0, "case_name": "\u2764" * 22 + " " * 19 + _FORGED},
])
def test_no_bundle_field_can_begin_a_visual_row_with_a_forged_verdict(tmp_path, scope):
    """Round 3 security read: on an 80-column terminal, no row but the script's own verdict begins with VERIFIED."""
    import json
    import subprocess
    import sys

    p = tmp_path / "b.json"
    manifest = {"scope": {k: v for k, v in scope.items() if k != "case_name"}, "items": []}
    if "case_name" in scope:
        manifest["case_name"] = scope["case_name"]
    p.write_text(json.dumps({"manifest": manifest, "signature": "00", "public_key": "00"}), encoding="utf-8")
    out = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                         capture_output=True, text=True, encoding="utf-8", cwd=_ROOT).stdout
    rows = [row for line in out.splitlines() for row in _terminal_rows(line, 80)]
    verdicts = [r for r in rows if r.startswith("VERIFIED")]
    assert len(verdicts) == 1 and "True" not in verdicts[0], out



def _terminal_rows(line: str, width: int) -> list[str]:
    """``line`` as a terminal of ``width`` columns shows it: a wide or ambiguous East Asian character takes two columns
    and is never split across rows (as terminals draw it)."""
    import unicodedata

    rows, row, used = [], "", 0
    for ch in line:
        o = ord(ch)
        # a generous terminal: East Asian wide, ambiguous, hexagrams (wide in Unicode 16 and glibc), regional
        # indicators and pictographs drawn as emoji
        w = 2 if (unicodedata.east_asian_width(ch) in ("W", "F", "A") or 0x4DC0 <= o <= 0x4DFF
                  or 0x1F1E6 <= o <= 0x1F1FF or 0x2600 <= o <= 0x27BF) else 1
        if used + w > width:
            rows.append(row)
            row, used = "", 0
        row += ch
        used += w
    rows.append(row)
    return rows


def test_the_appendix_says_no_word_has_forms_beside_an_ignored_meaning():
    """Round 4 read B: an ignored meaning alone leaves the "no term has forms" line in place (it is still true)."""
    from src.reporting.methods import _reading_lines

    text = "\n".join(_reading_lines({"expand": True, "near": 5, "expanded_terms": [], "senses_not_applied": ["bank:Q1"]}))
    assert "The meaning chosen for `bank` is not one of its meanings, so it was ignored" in text
    assert "No term of the query, as typed, was found" in text
    text = "\n".join(_reading_lines({"expand": True, "near": 5, "expanded_terms": [], "not_expanded_single_letter": ["d"]}))
    assert "No term of the query, as typed, was found" not in text and "a single letter of an alphabet" in text


@pytest.mark.parametrize("payload", ["中" * 10 + "xxx" + _FORGED, "é" * 15 + "x" * 2 + _FORGED])
def test_a_console_that_is_not_utf8_gets_no_forged_row_either(tmp_path, payload):
    """Round 6 read B: on a cp1252 or ASCII console an unencodable character prints as a long escape; the verifier now
    escapes every non-ASCII character itself there, so what it measures is what it prints."""
    import json
    import os
    import subprocess
    import sys

    p = tmp_path / "b.json"
    p.write_text(json.dumps({"manifest": {"case_name": payload, "items": []}, "signature": "00", "public_key": "00"}),
                 encoding="utf-8")
    for enc in ("cp1252", "ascii"):
        raw = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                             capture_output=True, cwd=_ROOT, env={**os.environ, "PYTHONIOENCODING": enc}).stdout
        out = raw.decode(enc)
        rows = [row for line in out.splitlines() for row in _terminal_rows(line, 80)]
        verdicts = [r for r in rows if r.startswith("VERIFIED")]
        assert len(verdicts) == 1 and "True" not in verdicts[0], out


@pytest.mark.parametrize("signer", [
    {"ed25519_pub": "00", "ml_dsa_variant": "a" * 62, "ml_dsa_pub": _FORGED},
    {"ed25519_pub": "00", "ml_dsa_variant": "a" * 102, "ml_dsa_pub": _FORGED},
    {"ed25519_pub": "\u4dc0" * 31 + "x" + _FORGED},
])
def test_the_custody_verifier_prints_no_forged_row(tmp_path, signer):
    """Round 6 security reads: the custody verifier shares the console helpers; its two signer fields shared a line."""
    import json
    import subprocess
    import sys

    p = tmp_path / "c.json"
    p.write_text(json.dumps({"entries": [], "signer": signer}), encoding="utf-8")
    out = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_custody.py"), str(p)],
                         capture_output=True, text=True, encoding="utf-8", cwd=_ROOT).stdout
    for width in (80, 100, 120):
        rows = [row for line in out.splitlines() for row in _terminal_rows(line, width)]
        verdicts = [r for r in rows if r.startswith("VERIFIED")]
        assert len(verdicts) == 1 and "True" not in verdicts[0], out
