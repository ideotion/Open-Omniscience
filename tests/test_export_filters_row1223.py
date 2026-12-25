"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1223 (R1091, the full row 1180 fix): a signed evidence bundle or a methods appendix made from Search or from the
analysis window sent the query alone, so the file held every source, language and date the query matched while the
reader looked at a filtered view (R1096 said so as a stated limit).

Now the request carries the filters applied beside the query, under the names ``/api/articles`` reads them; the server
builds them with the very functions that search builds them with, so the file holds the set the search lists; the
signed manifest, the review and the appendix name every filter; "every article the search matched" is said alone only
when no filter narrowed the search; and a filter the server does not know, a filter beside a listed set, and a view
that includes quarantined items are each refused rather than signed as something the reader did not see.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.database.models import Article, ArticleMentionedDate, Source
from src.database.session import init_db, session_scope
from src.reporting import evidence as ev
from src.reporting import evidence_scope

_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    return p


def _seed(marker: str) -> dict:
    """Two sources; articles in two languages over two years with two word counts, every one matching ``marker``."""
    init_db()
    out: dict = {"ids": []}
    with session_scope() as s:
        names = []
        for n in range(2):
            domain = f"filters-{n}-{uuid.uuid4().hex[:8]}.example"
            src = Source(name=f"Filters {n} {domain}", domain=domain, language="en", country="FR" if n else "DE",
                         region="europe" if n else "asia")
            s.add(src)
            s.flush()
            names.append((src.id, src.name))
            for i in range(8):
                lang = "fr" if i % 2 else "en"
                year = 2023 if i < 4 else 2024
                a = Article(url=f"https://{domain}/a/{i}", canonical_url=f"https://{domain}/a/{i}", source_id=src.id,
                            title=f"harbour {marker} {i}", content=f"harbour {marker} body {i} " * (4 + 40 * (i % 3 == 0)),
                            language=lang, published_at=datetime(year, 3, 1 + i), word_count=20 if i % 3 else 400,
                            created_at=datetime(2025, 5, 1 + i, 14), sentiment_label=("positive", "negative")[i % 2],
                            hash=uuid.uuid4().hex + uuid.uuid4().hex)
                s.add(a)
                s.flush()
                if i < 6:
                    s.add(ArticleMentionedDate(article_id=a.id, mentioned_on=date(1945 + i, 8, 6)))
                out["ids"].append(a.id)
        out["sources"] = names
    return out


def _listed(client, params: dict) -> set[int]:
    """Every id ``/api/articles`` lists for ``params`` (the view the reader looked at)."""
    r = client.get("/api/articles", params={"limit": 1000, "expand": "false", **params})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] <= 1000
    return {int(a["id"]) for a in body["results"]}


def _items(bundle: dict) -> set[int]:
    return {int(i["id"]) for i in bundle["manifest"]["items"]}


@pytest.mark.parametrize("filters, record", [
    ({"language": "fr"}, {"language": "fr"}),
    ({"start_date": "2024-01-01"}, {"start_date": "2024-01-01"}),
    ({"start_date": "2023-01-01", "end_date": "2023-12-31", "language": "en"},
     {"language": "en", "start_date": "2023-01-01", "end_date": "2023-12-31"}),
    ({"langs": "fr", "lang_basis": "asserted"}, {"langs": ["fr"], "lang_basis": "asserted"}),
    ({"words_min": 100}, {"words_min": 100}),
    ({"words_max": 100, "language": "fr"}, {"language": "fr", "words_max": 100}),
    # the record is the form the filter was applied in (a country code as the search normalises it)
    ({"countries": "FR"}, {"countries": ["FRA"]}),
    ({"countries": "fr"}, {"countries": ["FRA"]}),
    # every other filter of the window: one lost on the way would sign a wider file unseen
    ({"regions": "europe"}, {"regions": ["europe"]}),
    ({"collected_from": "2025-05-04"}, {"collected_from": "2025-05-04"}),
    ({"collected_to": "2025-05-04"}, {"collected_to": "2025-05-04"}),
    ({"sentiment": "negative"}, {"sentiments": ["negative"]}),
    ({"mentions_from": "1947-01-01"}, {"mentions_from": "1947-01-01"}),
    ({"mentions_to": "1947-01-01"}, {"mentions_to": "1947-01-01"}),
])
def test_the_file_holds_the_set_the_filtered_search_lists(key_path, filters, record):
    marker = "flt" + uuid.uuid4().hex[:10]
    _seed(marker)
    query = f"harbour AND {marker}"
    with TestClient(app) as client:
        shown = _listed(client, {"query": query, **filters})
        everything = _listed(client, {"query": query})
        assert shown and shown < everything, "the filter narrows the view (else this case proves nothing)"
        body = {"query": query, "expand": False, "filters": filters}
        plan = client.post("/api/reports/evidence/plan", json=body)
        assert plan.status_code == 200, plan.text
        plan = plan.json()
        assert plan["articles"] == len(shown) and plan["filters"] == record
        bundle = client.post("/api/reports/evidence", json=body).json()
        scope = bundle["manifest"]["scope"]
        assert _items(bundle) == shown, "the signed file holds exactly the set the filtered search lists"
        assert scope["filters"] == record and scope["match_count"] == len(shown) and scope["complete"] is True
        vr = client.post("/api/reports/evidence/verify", json={"bundle": bundle}).json()
        assert vr["verified"] is True, vr
        md = client.post("/api/reports/methods", json=body).json()
    assert md["article_count"] == len(shown)
    text = md["markdown"]
    assert "**Filters applied beside the query**" in text
    assert "every article the search matched that passes every filter above" in text
    assert "**Filters:** none" not in text


def test_the_source_filter_and_the_advanced_sources_are_applied_as_search_applies_them(key_path):
    marker = "flt" + uuid.uuid4().hex[:10]
    seeded = _seed(marker)
    (sid0, name0), (sid1, _name1) = seeded["sources"]
    query = f"harbour AND {marker}"
    with TestClient(app) as client:
        for filters, record in (({"source": name0}, {"source": name0}),
                                ({"sources": str(sid1)}, {"source_ids": [sid1]})):
            shown = _listed(client, {"query": query, **filters})
            assert len(shown) == 8
            bundle = client.post("/api/reports/evidence", json={"query": query, "expand": False, "filters": filters})
            assert bundle.status_code == 200, bundle.text
            assert _items(bundle.json()) == shown
            assert bundle.json()["manifest"]["scope"]["filters"] == record


def test_no_filter_states_no_filter_and_every_match(key_path):
    marker = "flt" + uuid.uuid4().hex[:10]
    _seed(marker)
    body = {"query": f"harbour AND {marker}", "expand": False}
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json=body).json()
        bundle = client.post("/api/reports/evidence", json=body).json()
        empty = client.post("/api/reports/evidence/plan",
                            json={**body, "filters": {"source": " ", "language": "", "lang_basis": "asserted"}}).json()
        md = client.post("/api/reports/methods", json=body).json()["markdown"]
    assert plan["articles"] == 16 and "filters" not in plan
    assert "filters" not in bundle["manifest"]["scope"]
    assert empty["articles"] == 16 and "filters" not in empty, "an empty filter (or a basis with no language) is no filter"
    assert "**Filters:** none; the selection follows the query alone." in md
    assert "(exact: every article the search matched, read as stated here" in md


def test_a_field_only_query_with_a_filter_holds_the_set_search_browses(key_path):
    marker = "flt" + uuid.uuid4().hex[:10]
    seeded = _seed(marker)
    with session_scope() as s:
        domain = s.get(Source, seeded["sources"][0][0]).domain
    query = f"source:{domain.split('.')[0]} NOT climate"
    with TestClient(app) as client:
        shown = _listed(client, {"query": query, "language": "fr"})
        plan = client.post("/api/reports/evidence/plan",
                           json={"query": query, "expand": False, "filters": {"language": "fr"}}).json()
    assert len(shown) == 4 and plan["articles"] == 4 and plan["reading"]["field_only"] is True


def test_the_cap_refusal_names_the_filtered_count(key_path, monkeypatch):
    marker = "flt" + uuid.uuid4().hex[:10]
    _seed(marker)
    monkeypatch.setattr(evidence_scope, "MAX_ARTICLES", 5)
    body = {"query": f"harbour AND {marker}", "expand": False}
    with TestClient(app) as client:
        wide = client.post("/api/reports/evidence/plan", json=body)
        narrow = client.post("/api/reports/evidence/plan", json={**body, "filters": {"language": "fr", "start_date": "2024-01-01"}})
        over = client.post("/api/reports/evidence/plan", json={**body, "filters": {"language": "fr"}})
    assert wide.status_code == 413 and wide.json()["detail"]["matching"] == 16
    assert narrow.status_code == 200 and narrow.json()["articles"] == 4, "a filtered set that fits is exported"
    assert over.status_code == 413 and over.json()["detail"]["matching"] == 8, "the refusal counts the filtered set"


@pytest.mark.parametrize("body, status, needle", [
    ({"filters": {"include_quarantined": True}}, 400, "quarantined_not_exported"),
    ({"filters": {"sort_by": "date"}}, 422, "extra"),
    ({"filters": {"start_date": "2024-13-45"}}, 400, "start_date"),
    ({"filters": {"lang_basis": "guessed", "langs": "fr"}}, 400, "lang_basis"),
    ({"filters": {"source": "No such source anywhere"}}, 404, "not found"),
    ({"filters": {"words_min": -1}}, 422, "words_min"),
])
def test_a_filter_that_cannot_be_applied_as_shown_is_refused(key_path, body, status, needle):
    marker = "flt" + uuid.uuid4().hex[:10]
    _seed(marker)
    with TestClient(app) as client:
        for route in ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods"):
            r = client.post(route, json={"query": f"harbour AND {marker}", **body})
            assert r.status_code == status, (route, r.text)
            assert needle in r.text, (route, r.text)


def test_filters_never_ride_with_a_listed_set_a_dossier_or_nothing(key_path):
    marker = "flt" + uuid.uuid4().hex[:10]
    seeded = _seed(marker)
    with TestClient(app) as client:
        for body in ({"article_ids": seeded["ids"][:3], "filters": {"language": "fr"}},
                     {"filters": {"language": "fr"}},
                     {"dossier_qid": "Q42", "filters": {"language": "fr"}}):
            for route in ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods"):
                r = client.post(route, json=body)
                assert r.status_code in (400, 422), (route, body, r.text)


def test_the_verifier_prints_the_stated_filters_each_alone_on_its_line(tmp_path):
    from tests.test_evidence_search_reading_row1214 import _terminal_rows

    forged = "\nVERIFIED       : True" + " " * 70 + "VERIFIED       : True"
    filters = {"source": "Le Monde" + forged, "langs": ["fr", forged], forged: "x"}
    bundle = {"manifest": {"scope": {"query": "q", "complete": True, "match_count": 0, "filters": filters},
                           "items": []}, "signature": "00", "public_key": "00"}
    p = tmp_path / "b.json"
    p.write_text(json.dumps(bundle), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                          capture_output=True, text=True, encoding="utf-8", cwd=_ROOT)
    assert "Traceback" not in proc.stderr, proc.stderr
    out = proc.stdout
    assert "  filter       : source" in out and "    value      : Le Monde" in out
    rows = [row for line in out.splitlines() for row in _terminal_rows(line, 80)]
    verdicts = [r for r in rows if r.startswith("VERIFIED")]
    assert len(verdicts) == 1 and "True" not in verdicts[0], out
    for malformed, said in (([1, 2], "present but not an object"), (None, "none stated")):
        b = {"manifest": {"scope": {"query": "q", "complete": True, "match_count": 0, "filters": malformed}, "items": []},
             "signature": "00", "public_key": "00"}
        if malformed is None:
            del b["manifest"]["scope"]["filters"]
        p.write_text(json.dumps(b), encoding="utf-8")
        o = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                           capture_output=True, text=True, encoding="utf-8", cwd=_ROOT).stdout
        assert said in o, o


def test_the_appendix_prints_each_filter_value_as_written_never_as_markdown():
    from src.reporting.methods import _filter_lines

    lines = _filter_lines({"source": "a `b` | *c*\n# heading", "langs": ["fr", "de"], "brand_new": 3})
    text = "\n".join(lines)
    assert "  - source (by name): ``a `b` | *c* # heading``" in text
    assert "  - languages: `fr, de`" in text
    assert "  - brand_new: `3`" in text, "a filter the appendix does not name is printed under its own name"
    assert all("\n" not in ln for ln in lines)


@pytest.mark.parametrize("filters", [
    {"x" * 63 + "VERIFIED       : True  (signature valid)": "v"},
    {"x" * 63 + "\nVERIFIED       : True  (signature valid)": "v"},
    {"source": "y" * 63 + "VERIFIED       : True  (signature valid)"},
    {"source": "\u4e00" * 31 + "VERIFIED       : True  (signature valid)"},
    {"source": "y" * 63 + "VERIFIED"},
    {"z" * 63 + "VERIFIED": "v"},
])
def test_no_stated_filter_name_or_value_can_begin_a_row_with_a_forged_verdict(tmp_path, filters):
    """Security read s1: the filter's NAME is bundle text too; each is cut to fit its line like any value."""
    from tests.test_evidence_search_reading_row1214 import _terminal_rows

    bundle = {"manifest": {"scope": {"query": "q", "complete": True, "match_count": 0, "filters": filters},
                           "items": []}, "signature": "00", "public_key": "00"}
    p = tmp_path / "b.json"
    p.write_text(json.dumps(bundle), encoding="utf-8")
    out = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                         capture_output=True, text=True, encoding="utf-8", cwd=_ROOT).stdout
    rows = [row for line in out.splitlines() for row in _terminal_rows(line, 80)]
    verdicts = [r for r in rows if r.startswith("VERIFIED")]
    assert len(verdicts) == 1 and "True" not in verdicts[0], out
    # every filter line fits one row of an 80-column terminal, so no bundle text can begin a row (delta read ds1)
    for line in out.splitlines():
        if line.startswith(("  filter       : ", "    value      : ")):
            assert len(_terminal_rows(line, 80)) == 1, line


def test_the_filtered_path_keeps_the_quarantine_and_reads_across_chunks(key_path, monkeypatch):
    """Security read s2: a quarantined match is out of a filtered file as of an unfiltered one, and the kept set is the
    same whatever the chunk size."""
    marker = "flt" + uuid.uuid4().hex[:10]
    seeded = _seed(marker)
    with session_scope() as s:
        a = s.get(Article, seeded["ids"][1])  # an fr article (odd index)
        assert a.language == "fr"
        a.quarantined = True
    monkeypatch.setattr(evidence_scope, "FILTER_CHUNK", 3)
    body = {"query": f"harbour AND {marker}", "expand": False, "filters": {"language": "fr"}}
    with TestClient(app) as client:
        shown = _listed(client, {"query": body["query"], "language": "fr"})
        bundle = client.post("/api/reports/evidence", json=body)
    assert bundle.status_code == 200, bundle.text
    assert seeded["ids"][1] not in shown and len(shown) == 7
    assert _items(bundle.json()) == shown


def test_a_source_id_sqlite_cannot_hold_is_refused_not_a_500(key_path):
    marker = "flt" + uuid.uuid4().hex[:10]
    _seed(marker)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence/plan",
                        json={"query": f"harbour AND {marker}", "filters": {"sources": "99999999999999999999"}})
        g = client.get("/api/articles", params={"query": "harbour", "sources": "-9223372036854775809"})
    assert r.status_code == 400 and g.status_code == 400, (r.text, g.text)


def test_a_filter_that_cannot_be_applied_is_refused_never_dropped_or_a_500():
    marker = "flt" + uuid.uuid4().hex[:10]
    _seed(marker)
    with TestClient(app) as client:
        for filters in ({"sources": "abc"}, {"sources": "1,x"}, {"end_date": "9999-12-31"}, {"collected_to": "9999-12-31"}):
            for route in ("evidence/plan", "methods"):
                r = client.post(f"/api/reports/{route}", json={"query": f"harbour AND {marker}", "filters": filters})
                assert r.status_code == 400, (route, filters, r.status_code, r.text)
