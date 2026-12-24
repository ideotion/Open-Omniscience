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
    assert read["one_state"] is True and read["library_as_of"].endswith("+00:00") and read["library_as_of_within_s"] >= 1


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
    assert "every article and count here is from that one state of it" in out["markdown"]
    assert f"- **Library read at:** {as_of} (to within " in out["markdown"]


def test_a_dossier_file_holds_one_state_and_names_what_was_read_apart(key_path, library, monkeypatch):
    from src.reporting import dossier_evidence

    real = dossier_evidence.dossier_selection

    def selection(session, qid, lang="en"):
        assert read_snapshot.holds_snapshot(session.get_bind()), "the dossier's own reads use the same snapshot"
        sel = real(session, qid, lang)
        block = {**sel.block, "rails": [{"key": "wikipedia", "lane": {"pages": [{"title": "Q"}]}},
                                         {"key": "map", "lane": {"available": False, "reason": "lane-never-run"}},
                                         {"key": "elections", "events": []}, {"key": "news", "articles": 3}]}
        _rewrite(library[1])
        return dossier_evidence.DossierSelection(article_ids=list(library), block=block, left_out=None)

    monkeypatch.setattr(dossier_evidence, "dossier_selection", selection)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"dossier_qid": QID})
    assert r.status_code == 200, r.text
    m = r.json()["manifest"]
    _assert_old_state(m, library)
    assert m["library_read"]["read_separately"] == [
        "Wikipedia lane's own store: the pages listed, or none",
        "OpenStreetMap lane's own store: the map objects, or none",
        "the app's event catalogue: agenda and election dates"]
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
    monkeypatch.setattr(signed_read, "read_limit_s", lambda: 0.000001)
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


def test_the_limit_is_never_off_nor_useless(monkeypatch, caplog):
    for bad in ("0", "-1", "nan", "inf", "x", "0.001", "9.9", "3601", "86400"):
        caplog.clear()
        monkeypatch.setenv("OO_EVIDENCE_READ_LIMIT_S", bad)
        assert signed_read.read_limit_s() == 600.0
        assert "OO_EVIDENCE_READ_LIMIT_S" in caplog.text, bad
    for value, want in (("", 600.0), ("10", 10.0), ("3600", 3600.0)):
        monkeypatch.setenv("OO_EVIDENCE_READ_LIMIT_S", value)
        assert signed_read.read_limit_s() == want


def test_the_search_count_never_outlasts_the_whole_read(monkeypatch):
    """The statement limit replaces the enclosing one while it runs, so it is given what is left of it."""
    from src.database.maintenance import StatementTimeout, statement_deadline

    init_db()
    monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "3600")
    with SessionLocal() as db:
        assert evidence_scope._count_limit_s(db) == 3600.0
        with statement_deadline(db, seconds=20):
            assert 0 < evidence_scope._count_limit_s(db) <= 20
        monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "nan")
        with statement_deadline(db, seconds=20):
            assert 0 < evidence_scope._count_limit_s(db) <= 20
        monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "0")
        with statement_deadline(db, seconds=20):
            assert evidence_scope._count_limit_s(db) == 0, "no inner block: the enclosing one stays in force"
        monkeypatch.setenv("OO_STATEMENT_TIMEOUT_S", "5")
        with statement_deadline(db, seconds=0.000001), pytest.raises(StatementTimeout):
            evidence_scope._count_limit_s(db)


@pytest.mark.parametrize("steps,within", [((0.0, 0.2), 1), ((0.0, 2.4), 3), ((3.0, 0.0), 4)])
def test_the_margin_covers_the_clock_even_when_it_is_set_back(monkeypatch, steps, within):
    from datetime import UTC, datetime, timedelta

    init_db()
    start, looks = datetime(2026, 12, 24, 20, 0, 0, 900000, tzinfo=UTC), list(steps)

    class Clock:
        @staticmethod
        def now(_tz):
            return start + timedelta(seconds=looks.pop(0))

    monkeypatch.setattr(signed_read, "datetime", Clock)
    with SessionLocal() as db, signed_read.signed_read(db) as read:
        said = datetime.fromisoformat(read.at)
    assert read.within_s == within
    assert all(abs((start + timedelta(seconds=s) - said).total_seconds()) <= within for s in steps)


def test_one_such_read_at_a_time(key_path, library, monkeypatch):
    real, second = reporting._selection, []

    def wrapped(req, db):
        if not second:
            second.append(None)
            second[0] = client.post("/api/claims/trail-bundle", json={"claim": WORD, "query": WORD, "expand": False})
        return real(req, db)

    monkeypatch.setattr(reporting, "_selection", wrapped)
    with TestClient(app) as client:
        first = client.post("/api/reports/evidence", json={"query": WORD, "expand": False})
        after = client.post("/api/reports/evidence", json={"query": WORD, "expand": False})
    assert second[0].status_code == 429 and second[0].json()["detail"] == signed_read.ANOTHER_READ
    assert first.status_code == 200 and after.status_code == 200, "the slot is given back"


def test_a_wipe_sees_a_running_export_as_a_holder_of_the_library(library):
    """The snapshot is in no pool, so the pool's own count said 0 while it held the store open and a panic wipe reported a
    clean erase (``dispose_engine`` is where both erase paths ask)."""
    from src.database import session as session_module

    before = session_module._snapshots_out()
    with SessionLocal() as db, signed_read.signed_read(db) as read:
        assert read.db.get(Article, library[0]) is not None
        assert session_module._snapshots_out() == before + 1
        seen = session_module.dispose_engine()["checked_out"]
        assert seen is None or seen >= 1, seen
    assert session_module._snapshots_out() == before


def test_a_snapshot_that_cannot_be_counted_is_unknown_never_none_open(monkeypatch):
    from src.database import session as session_module

    def broken():
        raise RuntimeError("x")

    monkeypatch.setattr(read_snapshot, "open_snapshots", broken)
    assert session_module._snapshots_out() is None


def test_a_refused_trail_leaves_no_new_custody_key(library, monkeypatch):
    from src.analytics import claim_bundle
    from src.custody import signing
    from src.database.maintenance import StatementTimeout

    monkeypatch.setattr(signing, "HybridSigner", lambda *a, **k: pytest.fail("a key was looked for"))

    looks: list[int] = []

    def late(*_a, **_k):
        looks.append(1)
        if len(looks) == 2:  # the first look is the route's own, after the trail; the second is the one before the key
            raise StatementTimeout("late")

    monkeypatch.setattr(signed_read.SignedRead, "check", late)
    monkeypatch.setattr(claim_bundle, "sample_checked_ids", lambda *_a: set())
    with TestClient(app) as client:
        r = client.post("/api/claims/trail-bundle", json={"claim": WORD, "query": WORD, "expand": False})
    assert r.status_code == 503 and r.json()["detail"] == signed_read.READ_TIMEOUT, r.text
    assert len(looks) == 2


@pytest.mark.parametrize("path", ["/api/reports/evidence", "/api/reports/methods"])
def test_a_listed_read_is_stopped_between_its_chunks(key_path, library, monkeypatch, path):
    monkeypatch.setattr(evidence_scope, "deadline_expired", lambda _db: True)
    with TestClient(app) as client:
        r = client.post(path, json={"article_ids": library[:1]})
    assert r.status_code == 503 and r.json()["detail"] == signed_read.READ_TIMEOUT, r.text
    assert not key_path.exists()
    _assert_nothing_held()


def test_the_review_is_refused_past_the_limit_too(key_path, library, monkeypatch):
    from src.database.maintenance import StatementTimeout

    def late(*_a, **_k):
        raise StatementTimeout("late")

    monkeypatch.setattr(signed_read.SignedRead, "check", late)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence/plan", json={"article_ids": library[:1]})
    assert r.status_code == 503 and r.json()["detail"] == signed_read.READ_TIMEOUT, r.text
    _assert_nothing_held()


@pytest.mark.parametrize("held_now", [True, False])
def test_a_trail_says_one_thing_of_a_weather_slice(library, monkeypatch, held_now):
    """The trail was built saying the opposite a moment before: the file carries what the one read for it found."""
    from src.weather import openmeteo

    real = claims.build_workspace

    def built(*a, **k):
        ws = real(*a, **k)
        ws["corroboration"] = {**(ws.get("corroboration") or {}), "offers": [
            {"kind": "weather", "coords_from": None, "request_url": "https://x.example/a", "cached": not held_now}]}
        return ws

    monkeypatch.setattr(claims, "build_workspace", built)
    monkeypatch.setattr(openmeteo, "read_cached_slice", lambda _url: {"ok": True} if held_now else None)
    with TestClient(app) as client:
        r = client.post("/api/claims/trail-bundle", json={"claim": WORD, "query": WORD, "expand": False})
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(r.json()["zip_base64"]))) as zf:
        manifest, trail = json.loads(zf.read("manifest.json")), json.loads(zf.read("trail.json"))
    assert trail["corroboration"]["offers"][0]["cached"] is held_now and manifest["weather_slices"] == int(held_now)
    assert "weather slices" in manifest["library_read"]["read_separately"][0]


def test_the_offline_check_prints_what_was_read_and_when(key_path, library, tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    with TestClient(app) as client:
        bundle = client.post("/api/reports/evidence", json={"article_ids": library}).json()
    path = tmp_path / "b.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    script = Path(signed_read.__file__).resolve().parents[2] / "scripts" / "verify_evidence.py"
    out = subprocess.run([sys.executable, str(script), str(path)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert out.returncode == 0 and bundle["manifest"]["library_read"]["library_as_of"] in out.stdout, out.stdout + out.stderr


def test_what_a_dossier_read_apart_fits_the_offline_checks_lines():
    from src.reporting.dossier_evidence import read_separately

    said = read_separately({"rails": [{"key": "wikipedia", "lane": {}}, {"key": "map", "lane": {}}, {"key": "agenda"}]})
    assert len(said) == 3 and all(len(s) <= 62 for s in said), "scripts/verify_evidence.py cuts a longer value"


def test_the_refusals_are_ones_the_pages_translate():
    from pathlib import Path

    static = Path(signed_read.__file__).resolve().parents[1] / "static"
    evidence_js = (static / "app-evidence.js").read_text(encoding="utf-8")
    for said in (signed_read.READ_TIMEOUT, signed_read.ANOTHER_READ):
        assert f'"{said}"' in (static / "app-core.js").read_text(encoding="utf-8") and f'"{said}"' in evidence_js
        for p in sorted((static / "locales").glob("*.json")):
            assert json.loads(p.read_text(encoding="utf-8")).get(said), p.name
    claim_js = (static / "app-claim.js").read_text(encoding="utf-8")
    assert 't("The bundle could not be written:") + " " + ooServerText(msg)' in claim_js, "the claim page has no refusal words of its own"
