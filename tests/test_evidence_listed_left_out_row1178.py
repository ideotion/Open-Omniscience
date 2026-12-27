"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1178 (R1097): a signed evidence bundle or methods appendix made from an explicit article id list never holds an
article that is set aside (quarantined) or from a source whose delete is open. Before, the list was loaded with a bare
``Article.id IN (...)``, so such an article could be signed. Now:

* those articles are left out, and the review (``/evidence/plan``) shows how many and why before anything is written;
* the manifest records the same counts (``left_out``), inside the signature; the appendix says them too;
* a list left with nothing to hold for that reason is refused (422), so nothing is written and no key is made;
* the save sends back the counts the review showed and is refused (409) when the list no longer gives exactly them, and
  an article set aside between the export's own gate and its read refuses (409) too, rather than signing a set the
  reader did not see; verification refuses a malformed ``left_out``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.api.main import app
from src.database.models import Article, Source
from src.database.session import init_db, session_scope
from src.reporting import evidence as ev
from src.reporting import evidence_scope
from tests.js_source_helper import function_body


def _seed(n: int) -> list[int]:
    init_db()
    ids: list[int] = []
    with session_scope() as s:
        domain = f"evlist-{uuid.uuid4().hex[:8]}.example"
        src = Source(name=f"List {domain}", domain=domain, language="en")
        s.add(src)
        s.flush()
        for i in range(n):
            a = Article(url=f"https://{domain}/a/{i}", canonical_url=f"https://{domain}/a/{i}", source_id=src.id,
                        title=f"listed {i}", content=f"listed body {i} " * 5, language="en",
                        hash=uuid.uuid4().hex + uuid.uuid4().hex)
            s.add(a)
            s.flush()
            ids.append(a.id)
    return ids


@contextmanager
def _source_being_deleted(article_id: int):
    with session_scope() as s:
        source_id = s.get(Article, article_id).source_id
        s.execute(text("INSERT INTO derived_meta (key, value) VALUES (:k, '{}')"), {"k": f"segment_delete.source.{source_id}"})
    try:
        yield
    finally:
        with session_scope() as s:
            s.execute(text("DELETE FROM derived_meta WHERE key = :k"), {"k": f"segment_delete.source.{source_id}"})


@pytest.fixture()
def key_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "keys" / "evidence_ed25519.pem"
    monkeypatch.setattr(ev, "_default_key_path", lambda: p)
    return p


def test_a_quarantined_listed_article_is_left_out_counted_and_recorded(key_path):
    ids = _seed(4)
    with session_scope() as s:
        s.get(Article, ids[0]).quarantined = True
        s.get(Article, ids[1]).quarantined = None  # never judged: kept, as a search keeps it
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()
        bundle = client.post("/api/reports/evidence", json={"article_ids": ids, "case_name": "c"}).json()
        methods = client.post("/api/reports/methods", json={"article_ids": ids}).json()
    assert plan["articles"] == 3 and plan["left_out"] == {"quarantined": 1, "source_being_deleted": 0}
    m = bundle["manifest"]
    assert sorted(it["id"] for it in m["items"]) == sorted(ids[1:]) and m["item_count"] == 3
    assert m["left_out"] == {"quarantined": 1, "source_being_deleted": 0}
    assert ev.verify_bundle(bundle)[0] is True
    assert methods["article_count"] == 3
    md = methods["markdown"]
    assert "- **Left out:** 1 listed article(s), in neither the table nor the count: 1 set aside (quarantined), 0 from a source being deleted." in md
    assert "the listed ids that are stored articles and not left out, all listed below" in md
    assert "named no stored article" not in md


def test_an_article_of_a_source_being_deleted_is_left_out(key_path):
    ids = _seed(3)
    with _source_being_deleted(ids[0]), TestClient(app) as client:
        other = _seed(1)
        plan = client.post("/api/reports/evidence/plan", json={"article_ids": [*ids, *other]}).json()
        bundle = client.post("/api/reports/evidence", json={"article_ids": [*ids, *other]}).json()
    assert plan["articles"] == 1 and plan["left_out"] == {"quarantined": 0, "source_being_deleted": 3}
    assert [it["id"] for it in bundle["manifest"]["items"]] == other
    assert bundle["manifest"]["left_out"] == {"quarantined": 0, "source_being_deleted": 3}


def test_a_list_with_nothing_left_is_refused_and_no_key_is_made(key_path):
    ids = _seed(2)
    with session_scope() as s:
        for i in ids:
            s.get(Article, i).quarantined = True
    with TestClient(app) as client:
        for route in ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods"):
            r = client.post(route, json={"article_ids": ids})
            assert r.status_code == 422, route
            d = r.json()["detail"]
            assert d["reason"] == evidence_scope.LISTED_ALL_LEFT_OUT and d["quarantined"] == 2
            assert "Nothing was written" in d["error"] and str(ids[0]) not in d["error"]
    assert not key_path.exists()


def test_a_clean_list_writes_no_left_out_field(key_path):
    ids = _seed(2)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()
        bundle = client.post("/api/reports/evidence", json={"article_ids": ids}).json()
        md = client.post("/api/reports/methods", json={"article_ids": ids}).json()["markdown"]
    assert plan["left_out"] == {"quarantined": 0, "source_being_deleted": 0}
    assert "left_out" not in bundle["manifest"] and "Left out" not in md and "and not left out" not in md


def test_ids_that_name_no_article_are_still_counted_apart(key_path):
    ids = _seed(2)
    with session_scope() as s:
        s.get(Article, ids[0]).quarantined = True
    with TestClient(app) as client:
        md = client.post("/api/reports/methods", json={"article_ids": [*ids, 99_999_991]}).json()["markdown"]
    assert "1 of the ids named no stored article" in md and "**Left out:** 1 listed" in md


def test_an_article_set_aside_after_the_gate_is_in_the_state_the_file_names(key_path, monkeypatch):
    """Row 1525: the file is one state of the library and names its moment, so an article set aside after that moment is
    in it whole; the next file leaves it out. (Before, each chunk was read anew and this was a refusal.)"""
    ids = _seed(3)
    real = evidence_scope.gate_listed_ids
    done = []

    def gate_then_quarantine(db, given, **kw):
        kept, left = real(db, given, **kw)
        if not done:
            done.append(1)
            with session_scope() as s:  # set aside after the gate read it, before its chunk is read
                s.get(Article, ids[0]).quarantined = True
        return kept, left

    monkeypatch.setattr("src.api.reporting.gate_listed_ids", gate_then_quarantine)
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"article_ids": ids})
        later = client.post("/api/reports/evidence", json={"article_ids": ids})
    assert r.status_code == 200 and [i["id"] for i in r.json()["manifest"]["items"]] == sorted(ids)
    assert r.json()["manifest"]["library_read"]["one_state"] is True
    assert later.status_code == 200 and later.json()["manifest"]["left_out"]["quarantined"] == 1


def test_a_read_short_of_the_gate_is_still_refused(key_path, monkeypatch):
    """The last check stays: a file never holds fewer articles than were chosen, whatever the reader returns."""
    ids = _seed(3)
    real = evidence_scope.iter_articles
    monkeypatch.setattr("src.api.reporting.iter_articles", lambda db, wanted, **kw: real(db, wanted[1:], **kw))
    with TestClient(app) as client:
        r = client.post("/api/reports/evidence", json={"article_ids": ids})
        m = client.post("/api/reports/methods", json={"article_ids": ids})
    assert r.status_code == 409 and r.json()["detail"] == evidence_scope.LIST_CHANGED
    assert m.status_code == 409 and m.json()["detail"] == evidence_scope.LIST_CHANGED


def test_a_save_that_no_longer_matches_the_review_is_refused(key_path):
    ids = _seed(3)
    with TestClient(app) as client:
        plan = client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()
        expected = {"articles": plan["articles"], "left_out": plan["left_out"]}
        with session_scope() as s:  # set aside while the review is open
            s.get(Article, ids[0]).quarantined = True
        late = client.post("/api/reports/evidence", json={"article_ids": ids, "expected": expected})
        with session_scope() as s:  # and back: the review is true again
            s.get(Article, ids[0]).quarantined = False
        ok = client.post("/api/reports/evidence", json={"article_ids": ids, "expected": expected})
        with session_scope() as s:
            s.get(Article, ids[1]).quarantined = True
        plan2 = client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()
        with session_scope() as s:  # brought back after a review that showed it left out
            s.get(Article, ids[1]).quarantined = False
        back = client.post("/api/reports/evidence", json={"article_ids": ids,
                                                          "expected": {"articles": plan2["articles"], "left_out": plan2["left_out"]}})
        bad = client.post("/api/reports/evidence", json={"article_ids": ids,
                                                         "expected": {"articles": -1, "left_out": {"quarantined": 0, "source_being_deleted": 0}}})
    assert late.status_code == 409 and late.json()["detail"] == evidence_scope.LIST_CHANGED
    assert ok.status_code == 200 and ok.json()["manifest"]["item_count"] == 3
    assert plan2["left_out"]["quarantined"] == 1
    assert back.status_code == 409 and back.json()["detail"] == evidence_scope.LIST_CHANGED
    assert bad.status_code == 422


def test_the_gate_counts_the_same_across_chunks():
    ids = _seed(5)
    with session_scope() as s:
        s.get(Article, ids[1]).quarantined = True
        s.get(Article, ids[3]).quarantined = True
    with _source_being_deleted(ids[0]):
        other = _seed(2)
        with session_scope() as s:
            one = evidence_scope.gate_listed_ids(s, [*ids, *other], chunk=1)
            big = evidence_scope.gate_listed_ids(s, [*ids, *other])
    assert one == big
    assert sorted(one[0]) == sorted(other) and one[1] == {"quarantined": 2, "source_being_deleted": 3}  # each counted once, quarantine first


def test_the_left_out_counts_are_inside_the_signature_and_the_verifier_prints_them(tmp_path):
    key = ev.load_or_create_signing_key(tmp_path / "k.pem")
    bundle = ev.build_signed_bundle([], key, listed={"count": 0, "left_out": {"quarantined": 2, "source_being_deleted": 1}})
    assert bundle["manifest"]["left_out"] == {"quarantined": 2, "source_being_deleted": 1}
    assert ev.verify_bundle(bundle)[0] is True
    f = tmp_path / "b.json"
    f.write_text(json.dumps(bundle), encoding="utf-8")
    script = Path(__file__).resolve().parents[1] / "scripts" / "verify_evidence.py"
    res = subprocess.run([sys.executable, str(script), str(f)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
    # row 1227: the line wraps at 79 columns with an indented rest (joined back, it reads as before)
    joined = res.stdout.replace("\n" + " " * 17, "")
    assert "left_out       : 2 set aside (quarantined), 1 from a source being deleted (as stated by the signer)" in joined
    assert all(len(row) <= 79 for row in res.stdout.splitlines() if row.startswith(("left_out", " " * 17)))
    bundle["manifest"]["left_out"]["quarantined"] = 0
    assert ev.verify_bundle(bundle)[0] is False


@pytest.mark.parametrize("bad", [[2], {"quarantined": "2", "source_being_deleted": 0}, {"quarantined": -1, "source_being_deleted": 0},
                                 {"quarantined": 1.0, "source_being_deleted": 0}, {"quarantined": True, "source_being_deleted": 0},
                                 {"quarantined": 1}, {"quarantined": 1, "source_being_deleted": 0, "x": 1}])
def test_malformed_left_out_counts_fail_verification_even_when_signed(tmp_path, bad):
    key = ev.load_or_create_signing_key(tmp_path / "k.pem")
    manifest = ev.build_manifest([])
    manifest["left_out"] = bad
    bundle = ev.sign_manifest(manifest, key)
    ok, reason = ev.verify_bundle(bundle)
    assert not ok and reason.startswith("left_out is malformed")
    if not isinstance(bad, dict):
        f = tmp_path / "b.json"
        f.write_text(json.dumps(bundle), encoding="utf-8")
        script = Path(__file__).resolve().parents[1] / "scripts" / "verify_evidence.py"
        res = subprocess.run([sys.executable, str(script), str(f)], capture_output=True, text=True)
        assert res.returncode == 1 and "left_out       : present but malformed" in res.stdout


def test_the_builder_refuses_a_listed_count_that_is_not_the_items():
    with pytest.raises(ev.ScopeIncomplete):
        ev.build_manifest([], listed={"count": 1, "left_out": {}})


def test_the_review_says_the_counts_and_the_refusals_in_the_readers_language():
    root = Path(__file__).resolve().parent.parent / "src" / "static"
    js = (root / "app-evidence.js").read_text(encoding="utf-8")
    assert "function evidenceLeftOutHtml(" in js and "evidenceLeftOutHtml(plan, tf)" in js
    assert 'd.reason === "listed_all_left_out"' in js and "(a listed article" in js
    # a save refused because the list changed reads the review again, so the next save sends the current counts
    save = function_body(js, "evidenceSave")
    assert "evidenceSaveBody(_evScope, _evPlan)" in save and "if (_evListChanged(e))" in save
    assert '"/api/reports/evidence/plan"' in save and "_evPlan = plan; _evPaint();" in save
    import json

    keys = [
        "{n} of the listed articles are left out and will not be in the file: {q} set aside (quarantined), {d} from a source being deleted. The file records these counts.",
        "Every listed article is set aside (quarantined) or from a source being deleted, so nothing is left to sign. Nothing was written.",
        "The library changed while this was being made, so the file would not hold what the review showed. Nothing was written; try again.",
        "The counts of left-out articles in the file are damaged.",
    ]
    for p in sorted((root / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in keys:
            assert k in d and d[k], (p.name, k[:30])
            if p.stem != "en":
                assert d[k] != k, (p.name, k[:30])


def test_an_id_outside_the_sqlite_range_is_refused_not_a_500(key_path):
    """Row 1189: an id of 2**63 or more (or below -2**63) is refused with 422 at the door, never a 500 from the driver."""
    ids = _seed(1)
    with TestClient(app) as client:
        for route in ("/api/reports/evidence/plan", "/api/reports/evidence", "/api/reports/methods"):
            for bad in (2**63, -(2**63) - 1, 10**30):
                r = client.post(route, json={"article_ids": [ids[0], bad]})
                assert r.status_code == 422, (route, bad, r.status_code)
        assert client.post("/api/reports/evidence/plan", json={"article_ids": [ids[0], 2**63 - 1]}).status_code == 200
    assert not key_path.exists()


def test_a_swap_that_keeps_the_counts_is_refused_by_the_reviewed_set_row1202(key_path):
    """Row 1202: the plan gives the SHA-256 of the reviewed ids and the save sends it back, so a list whose set changed
    while its counts did not (one article set aside, another brought back) is refused (409) and nothing is signed."""
    ids = _seed(3)
    with session_scope() as s:
        s.get(Article, ids[0]).quarantined = True
    try:
        with TestClient(app) as client:
            plan = client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()
            assert plan["ids_sha256"] == evidence_scope.ids_sha256(ids[1:])
            expected = {"articles": plan["articles"], "left_out": plan["left_out"], "ids_sha256": plan["ids_sha256"]}
            with session_scope() as s:  # the swap: the counts stay 2 kept, 1 set aside
                s.get(Article, ids[0]).quarantined = False
                s.get(Article, ids[1]).quarantined = True
            r = client.post("/api/reports/evidence", json={"article_ids": ids, "expected": expected})
            assert r.status_code == 409 and r.json()["detail"] == evidence_scope.LIST_CHANGED
            assert not key_path.exists()
            bad = client.post("/api/reports/evidence", json={"article_ids": ids, "expected": {**expected, "ids_sha256": "x"}})
            assert bad.status_code == 422
            fresh = client.post("/api/reports/evidence/plan", json={"article_ids": ids}).json()
            ok = client.post("/api/reports/evidence", json={"article_ids": ids, "expected": {
                "articles": fresh["articles"], "left_out": fresh["left_out"], "ids_sha256": fresh["ids_sha256"]}})
            assert ok.status_code == 200
            assert sorted(it["id"] for it in ok.json()["manifest"]["items"]) == sorted([ids[0], ids[2]])
    finally:
        with session_scope() as s:
            for i in ids:
                s.get(Article, i).quarantined = False
