"""The Crossref retraction join (row 1002; R1004; S07-01 S1): what leaves the computer, what is stored, and how it reads.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

No network: a fake session serves invented Crossref answers (``tests/fixtures/medical/crossref_work_*.json``, shaped as the
``updated-by`` entries Crossref documents for Retraction Watch; the live shape is re-read on the operator's networked check).
Mostly negative space, the ruling's own conditions: only the kept papers' DOIs are asked and nothing else rides along (no
key, no mailto, no contact detail, a generic client name); airplane mode refuses before the first request and ends a run by
name; the routes refuse without consent and name the kill switch; a failed request never erases an earlier answer; and a
paper never asked reads "not checked", never "not retracted", anywhere.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from src.ingest.fetch_verdict import NETWORK_REFUSED
from src.medical import crossref as C
from src.medical import fetch as F
from src.medical import store as M
from src.medical.lane_models import MedicalPaper, MedicalRetractionCheck
from src.versioned import store
from tests.js_source_helper import function_source

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "medical"
PUBMED = FIX / "pubmed_update_sample.xml"
RETRACTED = (FIX / "crossref_work_retracted.json").read_bytes()
NOTICE = (FIX / "crossref_work_correction.json").read_bytes()
NONE = (FIX / "crossref_work_none.json").read_bytes()
NOT_FOUND = b"Resource not found."


def _none_for(doi: str) -> bytes:
    """The no-notice fixture, about ``doi``: an answer only counts for the DOI it names."""
    data = json.loads(NONE)
    data["message"]["DOI"] = doi
    return json.dumps(data).encode()
DOI_A = "10.9999/jir.2024.001"  # PMID 90000001 in the PubMed fixture
DOI_B = "10.9999/preprint.3"  # PMID 90000003


@pytest.fixture
def medical(tmp_path, monkeypatch):
    store.dispose_all()
    monkeypatch.setenv("OO_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OO_DB_PLAINTEXT", "1")
    monkeypatch.setattr(C, "kill_switch_active", lambda: False)
    monkeypatch.setattr("src.stats.fetch.kill_switch_active", lambda: False)

    def _no_session(*_a, **_k):
        raise AssertionError("a test session must be passed in: nothing here may build a real one")

    monkeypatch.setattr(C, "_session", _no_session)
    try:
        yield tmp_path
    finally:
        store.dispose_all()


def _keep(*pmids: str) -> None:
    store.create_lane(M.LANE)
    w = M.Wanted()
    for p in pmids:
        w.add("pmid", p)
    body = gzip.compress(PUBMED.read_bytes())
    F.apply_body("pubmed25n1300.xml.gz", body, hashlib.md5(body, usedforsecurity=False).hexdigest(), w)


class _Resp:
    def __init__(self, url: str, body: bytes, status: int = 200) -> None:
        self.url = url
        self._body = body
        self.status_code = status
        self.headers: dict[str, str] = {}
        self.is_redirect = False
        self._content: bytes | None = None
        self._content_consumed = False

    def iter_content(self, n: int):
        for i in range(0, len(self._body), n):
            yield self._body[i : i + n]

    @property
    def content(self) -> bytes:
        return self._content if self._content is not None else self._body

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"status {self.status_code}")

    def close(self) -> None:
        pass


class _Session:
    max_redirects = 5

    def __init__(self, answers: dict[str, tuple[int, bytes] | Exception]) -> None:
        self.answers = answers
        self.asked: list[tuple[str, dict]] = []

    def get(self, url: str, **kw):
        self.asked.append((url, kw))
        a = self.answers.get(url, (404, NOT_FOUND))
        if isinstance(a, Exception):
            raise a
        return _Resp(url, a[1], a[0])


def _checks() -> dict[str, MedicalRetractionCheck]:
    with store.lane_session(M.LANE) as s:
        rows = s.execute(select(MedicalRetractionCheck)).scalars().all()
        for r in rows:
            s.expunge(r)
        return {r.doi: r for r in rows}


# --- reading one answer (pure) --------------------------------------------------------------------------------------


def test_a_retraction_watch_entry_reads_retracted_with_its_source_date_and_record():
    outcome, notices = C.read_answer(200, RETRACTED, DOI_A)
    assert outcome == "retracted"
    first = notices[0]
    assert first == {"type": "retraction", "source": "retraction-watch", "date": "2025-03-05", "record_id": "55501",
                     "notice_doi": "10.9999/jir.notice.7"}
    assert notices[1]["date"] == "2024-11" and notices[1]["notice_doi"] == "10.9999/jir.corr.2"


def test_a_notice_that_is_not_a_retraction_reads_notice_never_retracted():
    outcome, notices = C.read_answer(200, NOTICE, DOI_B)
    assert outcome == "notice" and notices[0]["type"] == "expression_of_concern"


def test_an_answer_with_no_notice_is_none_listed_and_only_from_a_real_answer():
    assert C.read_answer(200, NONE, "10.9999/clean.1") == ("none_listed", [])
    # Nothing that is not a readable answer ABOUT THIS DOI may become "none listed": that would read as cleared.
    bad = [
        (500, NONE), (429, b""), (200, b"not json"), (200, b'{"message": []}'), (200, b"\xff\xfe"),
        (200, b'{"message": {}}'),
        (200, b'{"status": "failed", "message": {"error": "x"}}'),
        (200, b'{"status": "ok", "message-type": "work", "message": {"DOI": "10.9999/clean.1", "updated-by": "retraction"}}'),
        (200, b'{"status": "ok", "message-type": "work", "message": {"DOI": "10.9999/clean.1", "updated-by": {"type": "retraction"}}}'),
        (200, b'{"status": "ok", "message-type": "work", "message": {"DOI": "10.9999/clean.1", "updated-by": ["retraction", {"type": null}]}}'),
        (200, b'{"status": "ok", "message-type": "work-list", "message": {"DOI": "10.9999/clean.1"}}'),
        (200, NONE.replace(b"10.9999/clean.1", b"10.9999/another.work")),  # an answer about another DOI
    ]
    for status, body in bad:
        assert C.read_answer(status, body, "10.9999/clean.1")[0] == "failed", (status, body)


def test_a_doi_crossref_does_not_know_is_its_own_outcome():
    assert C.read_answer(404, b"", DOI_A) == ("not_in_crossref", [])


def _work(entries) -> bytes:
    return json.dumps({"status": "ok", "message-type": "work", "message": {"DOI": DOI_A, "updated-by": entries}}).encode()


def test_an_entry_that_cannot_be_read_fails_the_answer_rather_than_vanish():
    # An unreadable entry may BE the retraction: the answer is "not checked", never a list with it quietly left out.
    for entry in ("retraction", {"type": ""}, {"type": True}, {"source": "publisher"}):
        assert C.read_answer(200, _work([{"type": "correction"}, entry]), DOI_A)[0] == "failed", entry


def test_odd_fields_inside_a_readable_entry_are_dropped_not_guessed():
    for updated in ({"date-parts": [["x"]]}, {"date-parts": {"a": 1}}, "2024", None, {"date-parts": []}):
        outcome, notices = C.read_answer(200, _work([{"type": "Retraction", "updated": updated, "DOI": "nope"}]), DOI_A)
        assert outcome == "retracted" and notices == [
            {"type": "retraction", "source": None, "date": None, "record_id": None, "notice_doi": None}], updated


def test_the_notices_kept_are_capped_with_retractions_first():
    entries = [{"type": "correction"}] * (C.MAX_NOTICES + 10) + [{"type": "retraction"}]
    outcome, notices = C.read_answer(200, _work(entries), DOI_A)
    assert outcome == "retracted" and len(notices) == C.MAX_NOTICES and notices[0]["type"] == "retraction"


@pytest.mark.parametrize("doi", ["10.9999/a%2Fb", "10.9999/a?x=1", "10.9999/a#b", "10.9999/a b", "10.9999/a\\b",
                                 "10.9999//double", "10.9999/../up", "11.9999/x", "10.99/short", "",
                                 "10.1234/./x", "10.1234/a/.", "10.1234/.", "10.1234/..;/x", "10.1234/..;/..;/members",
                                 "10.1234/a/", "10.1234/.;x/y"])
def test_a_doi_that_is_not_a_plain_path_is_never_sent(doi):
    assert not C.sendable(doi)


def test_ordinary_dois_are_sendable():
    for doi in (DOI_A, DOI_B, "10.1002/(sici)1097-4636(199706)35:4<1::aid>".replace("<1::aid>", "1"), "10.1016/s0140-6736(97)11096-0"):
        assert C.sendable(doi), doi


# --- what leaves the computer (R1004) -------------------------------------------------------------------------------


def test_only_the_kept_papers_dois_are_asked_one_request_each_with_nothing_else(medical):
    _keep("90000001", "90000002", "90000003")  # 90000002 has no DOI: it is not asked, and nothing else stands in for it
    s = _Session({C.WORKS_BASE + DOI_A: (200, RETRACTED), C.WORKS_BASE + DOI_B: (200, NOTICE)})
    out = C.run_check(session=s, sleep=lambda _s: None)
    urls = [u for u, _k in s.asked]
    assert sorted(urls) == sorted([C.WORKS_BASE + DOI_A, C.WORKS_BASE + DOI_B])
    for u, kw in s.asked:
        assert "?" not in u and "mailto" not in u.lower() and "@" not in u
        assert "params" not in kw and "headers" not in kw and "auth" not in kw
    assert out["by_outcome"] == {"retracted": 1, "notice": 1} and out["asked"] == 2


def test_the_session_is_held_to_the_works_directory_with_a_generic_client_name(monkeypatch):
    built: dict = {}
    monkeypatch.setattr("src.safety.fetcher.guarded_session", lambda **kw: built.update(kw) or object())
    C._session()  # this test does not take the fixture that guards _session
    assert built == {"user_agent": "OpenOmniscience", "allowed_hosts": ("api.crossref.org",), "allowed_path_prefixes": ("/v1/works/",)}
    assert "@" not in C.USER_AGENT and "mailto" not in C.USER_AGENT.lower() and "http" not in C.USER_AGENT


def test_airplane_mode_refuses_before_any_request_by_name(medical, monkeypatch):
    _keep("90000001")
    monkeypatch.setattr(C, "kill_switch_active", lambda: True)
    s = _Session({})
    with pytest.raises(RuntimeError, match=NETWORK_REFUSED):
        C.run_check(session=s, sleep=lambda _s: None)
    assert s.asked == [] and _checks() == {}


def test_airplane_mode_coming_on_ends_the_run_named_and_charges_no_doi(medical, monkeypatch):
    _keep("90000001", "90000003")
    calls = {"n": 0}

    def _switch() -> bool:
        calls["n"] += 1
        return calls["n"] > 2  # the run's pre-check and the first request pass; then the switch is on

    monkeypatch.setattr(C, "kill_switch_active", _switch)
    s = _Session({C.WORKS_BASE + DOI_A: (200, _none_for(DOI_A)), C.WORKS_BASE + DOI_B: (200, _none_for(DOI_B))})
    out = C.run_check(session=s, sleep=lambda _s: None)
    assert out["failed"] == {"error": "airplane_mode", "reason": NETWORK_REFUSED}
    assert len(s.asked) == 1 and set(_checks()) == {s.asked[0][0].removeprefix(C.WORKS_BASE)}


def test_an_install_with_no_medical_store_asks_nothing_and_creates_nothing(medical):
    s = _Session({})
    out = C.run_check(session=s, sleep=lambda _s: None)
    assert out["asked"] == 0 and s.asked == []
    assert not store.lane_path(M.LANE).exists()


def test_requests_are_paced_under_the_public_pool_limit(medical):
    _keep("90000001", "90000003")
    slept: list[float] = []
    C.run_check(session=_Session({}), sleep=slept.append)
    assert slept == [C.PAUSE_S] and C.PAUSE_S >= 0.2


# --- what is stored ------------------------------------------------------------------------------------------------


def test_a_failed_request_never_erases_an_earlier_answer(medical):
    _keep("90000001")
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, RETRACTED)}), sleep=lambda _s: None)
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: ConnectionError("down")}), sleep=lambda _s: None)
    row = _checks()[DOI_A]
    assert row.outcome == "retracted" and row.checked_at is not None
    assert row.error == "ConnectionError" and row.last_failed_at is not None


def test_a_doi_whose_only_attempts_failed_stays_not_checked(medical):
    _keep("90000001")
    out = C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (500, b"")}), sleep=lambda _s: None)
    assert out["by_outcome"] == {"failed": 1}
    with store.lane_session(M.LANE) as s:
        summ = M.retraction_summary(s)
        papers = M.papers_cited_by(s, {1: _wanted_pmid("90000001")})["papers"]
    assert summ["checked"] == 0 and summ["not_checked"] == 1
    assert papers[0]["crossref"]["checked_at"] is None


def test_never_checked_go_first_then_the_oldest_answer(medical):
    _keep("90000001", "90000003")
    with store.lane_session(M.LANE) as s:
        M.record_retraction_check(s, DOI_A, "none_listed", [], error_class=None, checked_at=datetime(2026, 1, 1, tzinfo=UTC))
        s.commit()
        todo, unsendable = M.retraction_todo(s, C.sendable)
    assert todo == [DOI_B, DOI_A] and unsendable == 0


def test_a_doi_that_cannot_be_sent_is_counted_never_asked(medical):
    _keep("90000001")
    with store.lane_session(M.LANE) as s:
        s.add(MedicalPaper(pmid=91, version=1, doi="10.9999/odd%20doi", provenance_class="journal", source_file="x"))
        s.commit()
    s2 = _Session({})
    out = C.run_check(session=s2, sleep=lambda _s: None)
    assert out["unsendable"] == 1 and all("%" not in u for u, _k in s2.asked)


def test_crossref_never_overwrites_the_pubmed_class(medical):
    _keep("90000001")
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, RETRACTED)}), sleep=lambda _s: None)
    with store.lane_session(M.LANE) as s:
        (cls,) = s.execute(select(MedicalPaper.provenance_class).where(MedicalPaper.pmid == 90000001)).one()
        paper = M.papers_cited_by(s, {1: _wanted_pmid("90000001")})["papers"][0]
    assert cls == "journal" and paper["provenance_class"] == "journal"
    assert paper["crossref"]["outcome"] == "retracted" and paper["crossref"]["notices"][0]["source"] == "retraction-watch"


def test_a_paper_never_asked_carries_no_crossref_answer(medical):
    _keep("90000001")
    with store.lane_session(M.LANE) as s:
        paper = M.papers_cited_by(s, {1: _wanted_pmid("90000001")})["papers"][0]
        summ = M.retraction_summary(s)
    assert paper["crossref"] is None
    assert summ == {"with_doi": 1, "no_doi_records": 0, "checked": 0, "not_checked": 1, "by_outcome": {}, "newest_check": None}


def test_no_column_of_the_checks_table_scores_a_paper():
    for col in MedicalRetractionCheck.__table__.columns:
        assert not any(w in col.name for w in ("score", "rating", "rank", "grade", "trust", "quality")), col.name


def _wanted_pmid(p: str) -> M.Wanted:
    w = M.Wanted()
    w.add("pmid", p)
    return w


# --- the routes ------------------------------------------------------------------------------------------------------


@pytest.fixture
def client(medical):
    from fastapi.testclient import TestClient

    from src.api.main import app

    return TestClient(app)


def test_the_route_refuses_under_airplane_mode_naming_it(client, monkeypatch):
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: True)
    r = client.post("/api/medical/crossref", json={"consent": True})
    assert r.status_code == 409 and r.json()["detail"] == NETWORK_REFUSED


def test_the_route_refuses_without_consent_and_says_the_dois_leave(client, monkeypatch):
    monkeypatch.setattr("src.ingest.kill_switch_active", lambda: False)
    for body in (None, {}, {"consent": False}):
        r = client.post("/api/medical/crossref", json=body)
        assert r.status_code == 400
        words = r.json()["detail"].split()
        assert "DOIs" in words and words[-1] == "api.crossref.org"  # word checks, not a substring (CodeQL alert 448)


def test_the_status_carries_the_consent_words_and_counts_never_a_verdict(client):
    d = client.get("/api/medical/status").json()["crossref"]
    assert d["host"] == "api.crossref.org"
    assert "leave your computer" in d["consent"] and "not checked, not cleared" in d["caveat"]
    assert d["not_checked"] == 0 and d["checked"] == 0 and not store.lane_path(M.LANE).exists()


# --- the surface: "not checked" never reads as "not retracted" --------------------------------------------------------


def test_the_surface_never_says_not_retracted_and_states_source_and_date():
    js = (ROOT / "src" / "static" / "app-medical.js").read_text(encoding="utf-8")
    html = (ROOT / "src" / "static" / "index.html").read_text(encoding="utf-8")
    block = function_source(js, "_crossrefHtml")
    assert "not retracted" not in block.lower() and "Retraction: not checked with Crossref." in block
    assert "{kind}, reported by {source} ({date})" in block and "Crossref, asked {date}:" in block
    assert "not proof the paper stands" in block
    # The consent popup names what leaves; the panel says it before any click, visibly.
    assert "Send the DOIs of the papers kept here to api.crossref.org" in js
    assert "The DOIs of those papers leave your computer" in html
    assert 'id="medical-crossref-btn" title="Sends the DOIs of the papers kept here to api.crossref.org.' in html


def test_the_new_strings_ship_in_all_twelve_locales():
    en = json.loads((ROOT / "src" / "static" / "locales" / "en.json").read_text(encoding="utf-8"))
    keys = [k for k in en if "Crossref" in k or "crossref" in k]
    assert len(keys) >= 20
    for lang in ("ar", "bn", "de", "es", "fr", "hi", "id", "ja", "pt", "ru", "zh"):
        loc = json.loads((ROOT / "src" / "static" / "locales" / f"{lang}.json").read_text(encoding="utf-8"))
        for k in keys:
            assert loc.get(k), (lang, k)
            assert set(re.findall(r"\{[a-z_]+\}", k)) == set(re.findall(r"\{[a-z_]+\}", loc[k])), (lang, k)


def test_a_later_not_found_never_wipes_an_earlier_answer(medical):
    _keep("90000001")
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, RETRACTED)}), sleep=lambda _s: None)
    C.run_check(session=_Session({}), sleep=lambda _s: None)  # Crossref now says 404 "Resource not found."
    row = _checks()[DOI_A]
    assert row.outcome == "retracted" and row.error == "not found after an earlier answer"


@pytest.mark.parametrize("status", [429, 503])
def test_a_throttle_ends_the_run_named_and_charges_nobody(medical, status):
    _keep("90000001", "90000003")
    s = _Session({C.WORKS_BASE + DOI_A: (status, b""), C.WORKS_BASE + DOI_B: (status, b"")})
    out = C.run_check(session=s, sleep=lambda _s: None)
    assert out["failed"]["error"] == "rate_limited" and len(s.asked) == 1 and _checks() == {}


def test_requests_that_get_no_answer_in_a_row_end_the_run(medical):
    _keep("90000001", "90000003")
    with store.lane_session(M.LANE) as sess:
        for i in range(5):
            sess.add(MedicalPaper(pmid=95 + i, version=1, doi=f"10.9999/more.{i}", provenance_class="journal", source_file="x"))
        sess.commit()
    s = _Session({C.WORKS_BASE + d: ConnectionError("down") for d in [DOI_A, DOI_B] + [f"10.9999/more.{i}" for i in range(5)]})
    out = C.run_check(session=s, sleep=lambda _s: None)
    assert out["failed"]["error"] == "unreachable" and len(s.asked) == C.MAX_FAILURES_IN_A_ROW


def test_protected_mode_with_no_proxy_ends_the_run_named_and_charges_nobody(medical):
    from src.safety.fetcher import TransportUnavailable

    _keep("90000001", "90000003")
    s = _Session({C.WORKS_BASE + DOI_A: TransportUnavailable("no proxy"), C.WORKS_BASE + DOI_B: TransportUnavailable("no proxy")})
    out = C.run_check(session=s, sleep=lambda _s: None)
    assert out["failed"]["error"] == "protected_mode_no_proxy" and len(s.asked) == 1 and _checks() == {}


def test_a_doi_crossref_does_not_know_counts_with_the_not_checked(medical):
    _keep("90000001", "90000003")
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, RETRACTED)}), sleep=lambda _s: None)  # DOI_B: 404
    with store.lane_session(M.LANE) as sess:
        summ = M.retraction_summary(sess)
    assert summ["checked"] == 1 and summ["not_checked"] == 1 and summ["by_outcome"]["not_in_crossref"] == 1


def test_an_online_click_still_asks_with_the_same_words():
    js = (ROOT / "src" / "static" / "app-medical.js").read_text(encoding="utf-8")
    assert "ensureOnline(crAsk, {confirmIfOnline: crAsk})" in js


def test_answers_that_are_not_records_in_a_row_end_the_run_too(medical):
    _keep("90000001", "90000003")
    with store.lane_session(M.LANE) as sess:
        for i in range(5):
            sess.add(MedicalPaper(pmid=95 + i, version=1, doi=f"10.9999/more.{i}", provenance_class="journal", source_file="x"))
        sess.commit()
    s = _Session({C.WORKS_BASE + d: (502, b"") for d in [DOI_A, DOI_B] + [f"10.9999/more.{i}" for i in range(5)]})
    out = C.run_check(session=s, sleep=lambda _s: None)
    assert out["failed"]["error"] == "unreachable" and len(s.asked) == C.MAX_FAILURES_IN_A_ROW
    assert all(r.outcome == "failed" and r.error == "HTTP 502" for r in _checks().values())


def test_deeply_nested_json_is_failed_never_a_crash():
    assert C.read_answer(200, b"[" * 100_000, DOI_A) == ("failed", [])


def test_an_answer_about_another_doi_is_named_as_such():
    other = json.dumps({"status": "ok", "message-type": "work", "message": {"DOI": "10.9999/prime.1"}}).encode()
    assert C.read_answer(200, other, DOI_A) == ("failed", [])
    assert C._unreadable_why(other, DOI_A) == "answer names another DOI"
    assert C._unreadable_why(b"<html>maintenance</html>", DOI_A) == "unreadable answer"


def test_a_not_found_that_keeps_an_earlier_answer_is_counted_apart(medical):
    _keep("90000001")
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, RETRACTED)}), sleep=lambda _s: None)
    out = C.run_check(session=_Session({}), sleep=lambda _s: None)
    assert out["by_outcome"] == {"not_found_kept": 1}


def test_a_prototype_key_never_names_a_notice_kind():
    js = (ROOT / "src" / "static" / "app-medical.js").read_text(encoding="utf-8")
    assert "Object.hasOwn(_CR_KIND, n.type)" in js and "Object.hasOwn(_CR_SOURCE, n.source)" in js


# --- Row 1050 (audit D3-7): a newer answer keeps the earlier one when it differs -------------------------------------


def test_a_retraction_crossref_no_longer_lists_stays_visible_with_its_date(medical):
    _keep("90000001")
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, RETRACTED)}), sleep=lambda _s: None)
    first = _checks()[DOI_A]
    C.run_check(session=_Session({C.WORKS_BASE + DOI_A: (200, _none_for(DOI_A))}), sleep=lambda _s: None)
    row = _checks()[DOI_A]
    assert row.outcome == "none_listed"  # the latest answer shows
    earlier = json.loads(row.history_json)
    assert [e["outcome"] for e in earlier] == ["retracted"]  # and the change is kept, never overwritten silently
    assert earlier[0]["checked_at"] == first.checked_at.isoformat() and earlier[0]["notices"]
    with store.lane_session(M.LANE) as s:
        papers = M.papers_cited_by(s, {1: _wanted_pmid("90000001")})["papers"]
    assert papers[0]["crossref"]["outcome"] == "none_listed"
    assert [e["outcome"] for e in papers[0]["crossref"]["earlier"]] == ["retracted"]


def test_the_same_answer_again_only_moves_its_date(medical):
    _keep("90000001")
    with store.lane_session(M.LANE) as s:
        for day in (1, 2, 3):
            M.record_retraction_check(s, DOI_A, "none_listed", [], error_class=None, checked_at=datetime(2026, 1, day, tzinfo=UTC))
        s.commit()
    row = _checks()[DOI_A]
    assert row.history_json is None and row.checked_at.day == 3


def test_the_same_notices_in_another_order_are_the_same_answer(medical):
    _keep("90000001")
    a, b = {"type": "retraction", "doi": "10.1/r"}, {"type": "correction", "doi": "10.1/c"}
    with store.lane_session(M.LANE) as s:
        M.record_retraction_check(s, DOI_A, "retracted", [a, b], error_class=None, checked_at=datetime(2026, 1, 1, tzinfo=UTC))
        M.record_retraction_check(s, DOI_A, "retracted", [b, a], error_class=None, checked_at=datetime(2026, 1, 2, tzinfo=UTC))
        s.commit()
    assert _checks()[DOI_A].history_json is None


def test_failures_and_a_late_not_found_add_nothing_to_the_earlier_answers(medical):
    _keep("90000001")
    with store.lane_session(M.LANE) as s:
        M.record_retraction_check(s, DOI_A, "failed", [], error_class="Timeout", checked_at=datetime(2026, 1, 1, tzinfo=UTC))
        M.record_retraction_check(s, DOI_A, "retracted", [{"type": "retraction"}], error_class=None,
                                  checked_at=datetime(2026, 1, 2, tzinfo=UTC))
        M.record_retraction_check(s, DOI_A, "failed", [], error_class="Timeout", checked_at=datetime(2026, 1, 3, tzinfo=UTC))
        M.record_retraction_check(s, DOI_A, "not_in_crossref", [], error_class=None, checked_at=datetime(2026, 1, 4, tzinfo=UTC))
        s.commit()
    row = _checks()[DOI_A]
    assert row.outcome == "retracted" and row.history_json is None


def test_the_earlier_answers_are_bounded_newest_kept(medical):
    _keep("90000001")
    with store.lane_session(M.LANE) as s:
        for i in range(M.RETRACTION_HISTORY_MAX + 5):
            outcome = "retracted" if i % 2 else "none_listed"
            M.record_retraction_check(s, DOI_A, outcome, [{"type": "retraction"}] if i % 2 else [], error_class=None,
                                      checked_at=datetime(2026, 1, 1, tzinfo=UTC).replace(microsecond=i))
        s.commit()
    earlier = json.loads(_checks()[DOI_A].history_json)
    assert len(earlier) == M.RETRACTION_HISTORY_MAX
    assert earlier[-1]["checked_at"].endswith(f".{M.RETRACTION_HISTORY_MAX + 3:06d}+00:00")


def test_a_lane_file_an_older_build_wrote_gains_the_column(medical):
    from sqlalchemy import text

    _keep("90000001")
    eng = store.lane_engine(M.LANE)
    with eng.begin() as c:
        c.execute(text("ALTER TABLE medical_retraction_checks DROP COLUMN history_json"))
    store.dispose_all()
    assert "medical_retraction_checks.history_json" in store.add_missing_columns(store.lane_engine(M.LANE))


def test_the_page_shows_the_change_and_a_dropped_retraction():
    js = Path("src/static/app-medical.js").read_text(encoding="utf-8")
    body = function_source(js, "_crossrefEarlierHtml")
    assert "Crossref's answer changed. Asked {date}, it listed {before}." in body
    assert "Retraction no longer listed by Crossref" in js and "_crossrefEarlierHtml(p.crossref)" in js
