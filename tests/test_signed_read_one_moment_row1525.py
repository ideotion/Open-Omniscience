"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1525: a signed file reads which articles match and then the articles themselves. An article rewritten in between was
signed as a match although it no longer was one. Each of the five exports (the review, the evidence file, the methods
appendix, an item's dossier, the claim trail) now reads one state of the library, says which, and lets go of it whatever
happens. These tests run on the app's own store (never an injected session), with the writer really writing in between.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
import uuid
import zipfile

import pytest
from fastapi.testclient import TestClient

from src.api import claims, reporting
from src.api.main import app
from src.database import read_snapshot
from src.database.models import Article, Source
from src.database.session import SessionLocal, engine, init_db
from src.reporting import evidence as ev
from src.reporting import evidence_scope, signed_read

WORD = "quokkazebra"
QID = "Q987654321"


@pytest.fixture()
def key_path(tmp_path, monkeypatch):
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    monkeypatch.setenv("OO_READ_MEMORY_STOP", "0")
    return p


@pytest.fixture()
def library():
    """Three articles that match, on the app's own store; taken away again at the end."""
    init_db()
    tag = uuid.uuid4().hex[:10]
    with SessionLocal() as db:
        src = Source(name=f"src {tag}", domain=f"{tag}.example")
        db.add(src)
        db.flush()
        rows = []
        for i in range(3):
            content = f"{WORD} report {i} on the harbour strike of the city {tag}"
            rows.append(Article(url=f"https://{tag}.example/{i}", canonical_url=f"https://{tag}.example/{i}",
                                title=f"{WORD} {i}", content=content, source_id=src.id,
                                hash=hashlib.sha256(content.encode()).hexdigest()))
        db.add_all(rows)
        db.flush()
        db.commit()
        ids, sid = [a.id for a in rows], src.id
    yield ids
    with SessionLocal() as db:
        db.query(Article).filter(Article.id.in_(ids)).delete(synchronize_session=False)
        db.query(Source).filter(Source.id == sid).delete(synchronize_session=False)
        db.commit()


def _rewrite(article_id: int) -> None:
    """What a lane does to an article in place: another title and text, that no longer match."""
    def work() -> None:
        with SessionLocal() as db:
            a = db.get(Article, article_id)
            a.title, a.content = "UNRELATED", "something else entirely"
            a.hash = hashlib.sha256(a.content.encode()).hexdigest()
            db.commit()

    t = threading.Thread(target=work)
    t.start()
    t.join(30)
    assert not t.is_alive(), "a writer is never held by the export"


def _once_after(monkeypatch, module, name: str, article_id: int) -> list:
    """The first call of ``module.name`` is followed by a rewrite of the article, before its caller goes on."""
    real, done = getattr(module, name), []

    def wrapped(*a, **k):
        out = real(*a, **k)
        if not done:
            done.append(1)
            _rewrite(article_id)
        return out

    monkeypatch.setattr(module, name, wrapped)
    return done


def _assert_old_state(manifest: dict, ids: list[int]) -> None:
    titles = {i["title"] for i in manifest["items"]}
    assert manifest["item_count"] == len(ids) and "UNRELATED" not in titles, titles
    assert {f"{WORD} {n}" for n in range(3)} == titles
    for item in manifest["items"]:
        n = item["title"].rsplit(" ", 1)[1]
        assert item["url"].endswith(f"/{n}") and item["content_sha256"] == item["stored_hash"], "the title, address and text hash of one entry are of one state"
    read = manifest["library_read"]
    assert read["one_state"] is True and read["library_as_of"].endswith("+00:00")


def _stored_title(article_id: int) -> str:
    with SessionLocal() as db:
        return db.get(Article, article_id).title


def test_the_evidence_file_holds_the_state_its_search_matched(key_path, library, monkeypatch):
    done = _once_after(monkeypatch, evidence_scope, "search_ids", library[1])
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"query": WORD, "expand": False})
    assert done and r.status_code == 200, r.text
    _assert_old_state(r.json()["manifest"], library)
    assert ev.verify_bundle(r.json())[0]
    assert _stored_title(library[1]) == "UNRELATED", "the writer really wrote in between"


def test_a_listed_evidence_file_holds_one_state(key_path, library, monkeypatch):
    done = _once_after(monkeypatch, reporting, "gate_listed_ids", library[1])
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"article_ids": library})
    assert done and r.status_code == 200, r.text
    _assert_old_state(r.json()["manifest"], library)


def test_the_review_counts_the_set_it_names(key_path, library, monkeypatch):
    real, done = reporting._selection, []

    def wrapped(req, db):
        out = real(req, db)
        if not done:
            done.append(1)
            with SessionLocal() as other:
                other.query(Article).filter(Article.id == library[0]).delete()
                other.commit()
        return out

    monkeypatch.setattr(reporting, "_selection", wrapped)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"query": WORD, "expand": False}).json()
        again = client.post("/api/reports/evidence/plan", json={"query": WORD, "expand": False}).json()
    assert done and plan["articles"] == 3 and plan["ids_sha256"] == evidence_scope.ids_sha256(library)
    assert again["articles"] == 2, "the next review sees the library as it is then"


def test_the_appendix_and_its_bundle_agree(key_path, library, monkeypatch):
    done = _once_after(monkeypatch, reporting, "build_methods_markdown", library[1])  # between its two reads
    with TestClient(app) as client:
        r = client.post("/api/reports/methods", json={"query": WORD, "expand": False, "include_bundle": True})
    assert done and r.status_code == 200, r.text
    out = r.json()
    _assert_old_state(out["bundle"]["manifest"], library)
    for item in out["bundle"]["manifest"]["items"]:
        assert item["title"] in out["markdown"] and item["url"] in out["markdown"]
    as_of = out["bundle"]["manifest"]["library_read"]["library_as_of"]
    assert f"- **Library read at:** {as_of}; every article and count here is as it was at that moment" in out["markdown"]


def test_a_dossier_file_holds_one_state_and_names_what_was_read_apart(key_path, library, monkeypatch):
    from src.reporting import dossier_evidence

    real = dossier_evidence.dossier_selection

    def selection(session, qid, lang="en"):
        assert read_snapshot.holds_snapshot(session.get_bind()), "the dossier's own reads use the same snapshot"
        sel = real(session, qid, lang)
        block = {**sel.block, "rails": [{"key": "wikipedia", "lane": {"pages": [{"title": "Q"}]}},
                                         {"key": "map", "lane": {"objects": []}}]}
        _rewrite(library[1])
        return dossier_evidence.DossierSelection(article_ids=list(library), block=block, left_out=None)

    monkeypatch.setattr(dossier_evidence, "dossier_selection", selection)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"dossier_qid": QID})
    assert r.status_code == 200, r.text
    m = r.json()["manifest"]
    _assert_old_state(m, library)
    assert m["library_read"]["read_separately"] == ["the Wikipedia pages listed (the Wikipedia lane's own store)"]
    assert ev.verify_bundle(r.json())[0]


def test_the_claim_trail_holds_one_state(library, monkeypatch):
    done = _once_after(monkeypatch, claims, "build_workspace", library[1])
    with TestClient(app) as client:
        r = client.post("/api/claims/trail-bundle", json={"claim": f"{WORD} harbour strike", "query": WORD, "expand": False})
    assert done and r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(r.json()["zip_base64"]))) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        trail = {a["id"]: a["title"] for a in json.loads(zf.read("trail.json"))["related"]["articles"]}
        files = {i: json.loads(zf.read(f"articles/{i}.json")) for i in library}
        readme = zf.read("README.md").decode()
    for i in library:
        assert files[i]["title"] == trail[i] and WORD in json.dumps(files[i])
    assert manifest["library_read"]["one_state"] is True
    assert f"Library read at: {manifest['library_read']['library_as_of']}" in readme


@pytest.mark.parametrize("path,body", [
    ("/api/reports/evidence", {"query": WORD, "expand": False}),
    ("/api/reports/evidence/plan", {"query": WORD, "expand": False}),
    ("/api/reports/methods", {"query": WORD, "expand": False}),
    ("/api/reports/evidence", {"dossier_qid": QID}),
    ("/api/claims/trail-bundle", {"claim": WORD, "query": WORD, "expand": False}),
])
def test_past_the_limit_nothing_is_signed_and_the_snapshot_is_let_go(key_path, library, monkeypatch, path, body):
    monkeypatch.setenv("OO_EVIDENCE_READ_LIMIT_S", "0.000001")
    with TestClient(app) as client:
        r = client.post(path, json=body)
    assert r.status_code == 503 and r.json()["detail"] in (signed_read.READ_TIMEOUT, evidence_scope.SCOPE_COUNT_TIMEOUT), r.text
    assert not key_path.exists()
    _assert_nothing_held()


def _assert_nothing_held() -> None:
    """No reader pins the write-ahead log: it can be emptied whole."""
    with engine.connect() as con:
        busy, _log, _done = con.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert busy == 0


@pytest.mark.parametrize("fail", [RuntimeError("boom"), None])
def test_an_error_or_a_refusal_lets_the_snapshot_go(key_path, library, monkeypatch, fail):
    def broken(*_a, **_k):
        if fail is not None:
            raise fail
        raise ev.ScopeIncomplete("refused")

    monkeypatch.setattr(reporting, "build_manifest", broken)
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.post("/api/reports/evidence", json={"query": WORD, "expand": False})
    assert r.status_code == (500 if fail is not None else 409)
    assert not key_path.exists()
    _rewrite(library[0])
    _assert_nothing_held()


def test_the_limit_is_never_off(monkeypatch):
    for bad in ("0", "-1", "nan", "inf", "x", ""):
        monkeypatch.setenv("OO_EVIDENCE_READ_LIMIT_S", bad)
        assert signed_read.read_limit_s() == 600.0
    monkeypatch.setenv("OO_EVIDENCE_READ_LIMIT_S", "30")
    assert signed_read.read_limit_s() == 30.0


def test_the_refusal_is_one_the_page_translates():
    from pathlib import Path

    static = Path(signed_read.__file__).resolve().parents[1] / "static"
    assert f'"{signed_read.READ_TIMEOUT}"' in (static / "app-core.js").read_text(encoding="utf-8")
    for p in sorted((static / "locales").glob("*.json")):
        assert signed_read.READ_TIMEOUT in json.loads(p.read_text(encoding="utf-8")), p.name
