"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1335: the "Show" choice above the analysis window's list (web, Wikipedia, newsletters, statistics, cited sources)
narrowed the list and not the files exported from the same window. Every export of that window now holds the articles
the list shows, and the signed file and the appendix name the choice. Found on the way: "Cited sources" (and the law and
hazard classes) matched no branch of the filter, so the list then showed every article.
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.catalog.provenance import PROVENANCE_CLASSES, provenance_of
from src.database.models import Article, Source
from src.database.session import init_db, session_scope
from src.reporting import evidence as ev
from src.reporting.evidence import verify_bundle

_ROOT = Path(__file__).resolve().parent.parent
_ROUTES = ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods")


@pytest.fixture()
def corpus(tmp_path, monkeypatch):
    """One article per kind of source, every one matching a word of its own."""
    monkeypatch.setattr(ev, "_default_key_path", lambda: tmp_path / "keys" / "evidence_ed25519.pem")
    init_db()
    tag = uuid.uuid4().hex[:8]
    marker = "shw" + tag
    sources = [
        (f"{tag}.wikipedia.org", "wiki"), (f"news-{tag}.example", None), (f"stat-{tag}.example", " Statistics "),
        (f"cited-{tag}.example", "cited"), (f"court-{tag}.example", "legal"), (f"patent-{tag}.example", "ip"),
        (f"law.{tag}.local", "gov"), (f"hazard.{tag}.local", None), (f"wikipedia.org.{tag}.example", "news"),
        (f"act-{tag}.example", "law"), (f"quake-{tag}.example", "hazard"), (f"late-{tag}.example", "cited\n"),
        (f"{tag}.wi\u212aipedia.org", "news"), (f"ship-{tag}.example", "shipping"),
    ]
    made: dict[int, str] = {}
    sids: list[int] = []
    with session_scope() as s:
        for domain, kind in sources:
            src = Source(name=f"Show {domain}", domain=domain, source_type=kind)
            s.add(src)
            s.flush()
            sids.append(src.id)
            url = f"https://{domain}/a"
            a = Article(url=url, canonical_url=url, source_id=src.id, title=f"harbour {marker}", content=f"harbour {marker}",
                        language="en", hash=uuid.uuid4().hex + uuid.uuid4().hex)
            s.add(a)
            s.flush()
            made[a.id] = provenance_of(domain, kind)
    yield marker, made
    with session_scope() as s:
        for aid in made:
            s.delete(s.get(Article, aid))
        s.flush()
        for sid in sids:
            s.delete(s.get(Source, sid))


def _of(made: dict[int, str], kind: str) -> set[int]:
    return {i for i, k in made.items() if k == kind}


def _csv_ids(text: str) -> set[int]:
    return {int(r["ID"]) for r in csv.DictReader(io.StringIO(text.lstrip("\ufeff")))}


@pytest.mark.parametrize("kind", PROVENANCE_CLASSES)
def test_every_file_holds_what_the_list_shows(corpus, kind):
    marker, made = corpus
    want = _of(made, kind)
    if kind == "newsletter":   # its two sources are fixed domains other tests own: none here, so nothing to hold
        assert not want
    else:
        assert want and want != set(made)
    ids = ",".join(map(str, made))
    with TestClient(app) as client:
        for view, scope in (({"query": f"harbour AND {marker}", "expand": "false"}, {"query": f"harbour AND {marker}", "expand": False}),
                            ({"ids": ids}, {"article_ids": list(made)})):
            shown = client.get("/api/articles", params={**view, "provenance": kind, "limit": 100}).json()
            assert {r["id"] for r in shown["results"]} == want and shown["total"] == len(want), (kind, view)
            assert all(r["provenance"] == kind for r in shown["results"])
            got = client.get("/api/articles/export", params={**view, "provenance": kind, "format": "csv"})
            assert got.status_code == 200 and _csv_ids(got.text) == want, (kind, view)
            assert got.headers["X-OO-Matches-Total"] == str(len(want)), "the total is of what the file holds, not of the set before the choice"
            got = client.get("/api/articles/export", params={**view, "provenance": kind, "format": "json"})
            assert got.status_code == 200 and got.text.count(f"harbour {marker}\"") >= len(want), (kind, view)
            body = {**scope, "filters": {"provenance": kind}}
            if not want:
                assert {client.post(r, json=body).status_code for r in _ROUTES} == {404}
                continue
            plan = client.post(_ROUTES[0], json=body).json()
            assert plan["articles"] == len(want) and plan["filters"] == {"provenance": kind}, plan
            r = client.post(_ROUTES[1], json={**body, "expected": {
                "articles": plan["articles"], "left_out": plan["left_out"], "ids_sha256": plan["ids_sha256"]}})
            assert r.status_code == 200, r.text
            bundle = r.json()
            manifest = bundle["manifest"]
            assert {int(i["id"]) for i in manifest["items"]} == want
            assert (manifest.get("scope") or manifest)["filters"] == {"provenance": kind}
            assert verify_bundle(bundle)[0] is True
            md = client.post(_ROUTES[2], json=body).json()
            assert md["article_count"] == len(want) and f"kind of source shown: `{kind}`" in md["markdown"]


def test_the_filter_and_the_label_name_the_same_class(corpus):
    """Every source, however its domain or type is written, is in the one class its label names."""
    from src.api.main import _provenance_sources

    odd = [("law.local", "news"), ("HAZARD.LOCAL.", None), ("Wikipedia.ORG", None), ("a.local", "ip "), ("b.local", "\tlegal"),
           ("c.example", "\u00a0Statistics"), ("d.example", "not-cited"), ("mailbox.import.local", "news")]
    with session_scope() as s:
        have = {d for (d,) in s.query(Source.domain)}
        new = [Source(name=f"Odd {d}", domain=d, source_type=k, feed_key=uuid.uuid4().hex) for d, k in odd if d not in have]
        s.add_all(new)
        s.flush()
        label = {i: provenance_of(d, k) for i, d, k in s.query(Source.id, Source.domain, Source.source_type)}
        for kind in PROVENANCE_CLASSES:
            got = set(_provenance_sources(s, kind))
            assert got == {i for i, c in label.items() if (c != "web" if kind == "web" else c == kind)}, kind
        s.rollback()


def test_a_listed_appendix_says_what_the_choice_left_out(corpus):
    _marker, made = corpus
    want = _of(made, "cited")
    with TestClient(app) as client:
        md = client.post(_ROUTES[2], json={"article_ids": [*made, 987654321], "filters": {"provenance": "cited"}}).json()["markdown"]
        whole = client.post(_ROUTES[2], json={"article_ids": list(made)}).json()["markdown"]
    assert f"{len(made) + 1} explicitly listed article id(s)" in md
    assert f"{len(made) + 1 - len(want)} of the listed ids are of another kind, or name no stored article." in md
    assert f"**Articles selected:** {len(want)} (exact: the listed ids that are stored articles, all listed below)" in md
    assert "narrowed" not in whole and "Not shown" not in whole


def test_a_quarantined_article_of_the_kind_is_not_counted_as_another_kind(corpus):
    """The two reasons an id is missing are counted apart: not of the kind shown, or of it and left out."""
    _marker, made = corpus
    want = _of(made, "cited")
    with session_scope() as s:
        s.get(Article, min(want)).quarantined = True
    with TestClient(app) as client:
        r = client.post(_ROUTES[2], json={"article_ids": list(made), "filters": {"provenance": "cited"}}).json()
    assert r["article_count"] == len(want) - 1 >= 1, r
    assert f"{len(made) - len(want)} of the listed ids are of another kind, or name no stored article." in r["markdown"]
    assert "quarantined" in r["markdown"]


@pytest.mark.parametrize("filters, status", [
    ({"provenance": "blog"}, 400), ({"provenance": "x" * 21}, 422), ({"provenance": "cited", "language": "fr"}, 400),
    ({"provenance": "cited", "include_quarantined": True}, 400), ({"language": "fr"}, 400),
])
def test_a_choice_that_cannot_be_applied_to_a_list_is_refused(corpus, filters, status):
    _marker, made = corpus
    with TestClient(app) as client:
        for route in _ROUTES:
            assert client.post(route, json={"article_ids": list(made), "filters": filters}).status_code == status, route


def test_the_offline_checker_prints_the_choice_of_a_listed_set(tmp_path):
    forged = "\nVERIFIED       : True"
    p = tmp_path / "b.json"
    for filters, said in (({"provenance": "cited" + forged}, "    value      : cited"), (["x"], "not an object"), (None, "not an object")):
        p.write_text(json.dumps({"manifest": {"items": [], "filters": filters}, "signature": "00", "public_key": "00"}), encoding="utf-8")
        out = subprocess.run([sys.executable, str(_ROOT / "scripts" / "verify_evidence.py"), str(p)],
                             capture_output=True, text=True, encoding="utf-8", cwd=_ROOT)
        assert "Traceback" not in out.stderr, out.stderr
        assert "listed set     : narrowed before signing" in out.stdout
        if filters is not None:
            assert said in out.stdout, out.stdout
        assert "\nVERIFIED       : True" not in out.stdout


def test_the_window_sends_the_choice_and_names_it_beside_the_buttons():
    html = (_ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    js = (_ROOT / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    for call in ("exportResults('csv', ", "exportResults('json', ", "exportMethods(", "exportEvidence("):
        assert f'data-on-click="{call}anExportParams())"' in html, call
    assert 'id="an-export-show"' in html
    assert js.count("_anPaintExportShow();") == 2, "painted when the choice changes and when a new analysis resets it"
