"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1364: "Summarize all", "Translate all" and "Run extractor" take the articles the search lists. They sent the query with
one source, one language and the publication dates; every other filter, and how the search read its words, was dropped.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.api import insights
from src.api.ai import AiExtractRequest, AiPromptRunRequest, _resolve_work
from src.api.llm import BulkLLMRequest, get_llm_client, prepare_bulk_run
from src.api.main import app
from src.api.run_selection import check_run_scope, scoped_search
from src.database.models import AiCustomPrompt, Article, DerivedMeta
from src.database.segment_delete import INTENT_PREFIX
from src.database.session import SessionLocal, session_scope
from src.monitoring import tasks
from tests.test_export_filters_row1223 import _listed, _seed

_ROOT = Path(__file__).resolve().parent.parent


class _Fake:
    def generate(self, prompt, **kw):  # pragma: no cover - the runs below are never started
        raise AssertionError("no model call is made here")


def _taken(body: dict) -> list[set[int]]:
    """The articles each kind of run takes for ``body``: the summaries, the AI keywords, a custom extractor."""
    out = []
    with SessionLocal() as db:
        tok, gen, ids = prepare_bulk_run(BulkLLMRequest(op="summarize", model="m", **body), db, ("ollama", _Fake()))
        gen.close()
        tasks.finish(tok)  # a stream that never started has no end of its own to do it
        out.append(set(ids))
        for model in (AiExtractRequest, AiPromptRunRequest):
            req = model(**body)
            check_run_scope(req)
            out.append({w.article_id for w in _resolve_work(
                db, article_ids=req.article_ids, query=req.query, source=req.source, language=req.language,
                start_date=req.start_date, end_date=req.end_date, cap=None, search=scoped_search(req) if req.scope is not None else None)})
    return out


@pytest.mark.parametrize("filters", [
    {"language": "fr"}, {"start_date": "2024-01-01"}, {"end_date": "2023-12-31", "language": "en"},
    {"langs": "fr", "lang_basis": "asserted"}, {"words_min": 100}, {"words_max": 100}, {"countries": "FR"},
    {"regions": "europe"}, {"collected_from": "2025-05-04"}, {"collected_to": "2025-05-04"}, {"sentiment": "negative"},
    {"mentions_from": "1947-01-01"}, {"mentions_to": "1947-01-01"}, {"provenance": "web"},
])
def test_every_run_takes_the_articles_the_filtered_search_lists(filters):
    marker = "run" + uuid.uuid4().hex[:10]
    _seed(marker)
    query = f"harbour AND {marker}"
    with TestClient(app) as client:
        shown, everything = _listed(client, {"query": query, **filters}), _listed(client, {"query": query})
    assert shown and (shown < everything or "provenance" in filters)
    for got in _taken({"query": query, "scope": {"expand": False, "filters": filters}}):
        assert got == shown


def test_a_source_id_and_a_search_with_filters_alone():
    seeded = _seed("run" + uuid.uuid4().hex[:10])
    sid = seeded["sources"][1][0]
    with TestClient(app) as client:
        shown = _listed(client, {"sources": str(sid)})
    assert len(shown) == 8
    for got in _taken({"scope": {"filters": {"sources": str(sid)}}}):
        assert got == shown


def test_items_set_aside_are_taken_only_when_the_search_shows_them():
    marker = "run" + uuid.uuid4().hex[:10]
    aside = _seed(marker)["ids"][0]
    with session_scope() as s:
        s.get(Article, aside).quarantined = True
    query = f"harbour AND {marker}"
    for filters, there in (({"words_min": 1}, False), ({"words_min": 1, "include_quarantined": True}, True)):
        with TestClient(app) as client:
            shown = _listed(client, {"query": query, **{k: str(v).lower() for k, v in filters.items()}})
        assert (aside in shown) is there
        for got in _taken({"query": query, "scope": {"expand": False, "filters": filters}}):
            assert got == shown


def test_the_words_are_read_as_the_search_read_them(monkeypatch):
    """Forms in other languages, exact mode and the NEAR distance reach the run; the old request always read the words plainly."""
    from src.api import main as main_mod

    seen: list[dict] = []
    real = main_mod._query_articles
    monkeypatch.setattr(main_mod, "_query_articles", lambda db, **kw: seen.append(kw) or real(db, **kw))
    marker = "run" + uuid.uuid4().hex[:10]
    _seed(marker)
    for scope, exact, near in (({"near": 7, "ui_lang": "fr", "sense": ["harbour:Q1"], "filters": {"provenance": "web"}}, False, 7), ({"exact": True, "near": 3}, True, 3)):
        seen.clear()
        _taken({"query": f"harbour AND {marker}", "scope": scope})
        assert len(seen) == 3
        for kw in seen:
            assert (kw["adv"].exact, kw["adv"].near) == (exact, near)
            assert kw["provenance"] == (None if exact else "web")
            assert (kw["expand"] is None) is exact, "exact mode widens no word, as in the search"
            if not exact:
                assert kw["expand"].prefer_language == "fr" and kw["expand"].pinned


def _a_prompt() -> int:
    with session_scope() as s:
        p = AiCustomPrompt(label=f"p {uuid.uuid4().hex[:8]}", prompt_text="list the names", output_kind="names", enabled=True)
        s.add(p)
        s.flush()
        return p.id


@pytest.mark.parametrize("custom", [False, True])
def test_the_extractor_routes_hand_the_scope_on(monkeypatch, custom):
    marker = "run" + uuid.uuid4().hex[:10]
    _seed(marker)
    query, asked = f"harbour AND {marker}", []

    class _Model:
        def generate(self, prompt, **kw):
            asked.append(prompt)
            return SimpleNamespace(text="harbour", model="m")

    app.dependency_overrides[get_llm_client] = _Model
    path = f"/api/ai/prompts/{_a_prompt()}/run" if custom else "/api/ai/keywords/extract"
    try:
        with TestClient(app) as client:
            shown = _listed(client, {"query": query, "language": "fr"})
            r = client.post(path, json={"query": query, "model": "m", "scope": {"expand": False, "filters": {"language": "fr"}}})
    finally:
        app.dependency_overrides.pop(get_llm_client, None)
    assert r.status_code == 200, r.text
    lines = [json.loads(x) for x in r.text.splitlines() if x.strip()]
    assert lines[-1]["event"] == "done" and lines[-1]["total"] == len(shown) and 0 < len(shown) < 16
    assert {x["article_id"] for x in lines if "article_id" in x} == shown


def test_a_source_being_deleted_is_left_out_of_a_named_set():
    ids = _seed("run" + uuid.uuid4().hex[:10])["ids"]
    with session_scope() as s:
        sid = s.get(Article, ids[0]).source_id
        gone = {i for i in ids if s.get(Article, i).source_id == sid}
        s.add(DerivedMeta(key=INTENT_PREFIX + str(sid), value=json.dumps({"v": 2, "source": sid, "segments": [], "shifts": {}})))
    try:
        assert gone and gone < set(ids)
        for got in _taken({"article_ids": ids}):
            assert got == set(ids) - gone
    finally:
        with session_scope() as s:
            s.query(DerivedMeta).filter(DerivedMeta.key == INTENT_PREFIX + str(sid)).delete()
        insights._read_cache.clear()


@pytest.mark.parametrize("custom", [False, True])
def test_a_named_set_leaves_out_what_is_set_aside_and_says_how_many(custom):
    ids = _seed("run" + uuid.uuid4().hex[:10])["ids"]
    with session_scope() as s:
        for i in ids[:3]:
            s.get(Article, i).quarantined = True
    with TestClient(app) as client:
        listed = {r["id"] for r in client.get("/api/articles", params={"ids": ",".join(map(str, ids))}).json()["results"]}
        for got in _taken({"article_ids": ids}):
            assert got == listed == set(ids[3:])

        class _Model:
            def generate(self, prompt, **kw):
                return SimpleNamespace(text="harbour", model="m")

        app.dependency_overrides[get_llm_client] = _Model
        path = f"/api/ai/prompts/{_a_prompt()}/run" if custom else "/api/ai/keywords/extract"
        try:
            r = client.post(path, json={"article_ids": ids[:4], "model": "m"})
        finally:
            app.dependency_overrides.pop(get_llm_client, None)
        none = client.post(path, json={"article_ids": ids[:3], "model": "m"})
        with SessionLocal() as db, pytest.raises(HTTPException) as refused:
            prepare_bulk_run(BulkLLMRequest(op="summarize", model="m", article_ids=ids[:3]), db, ("ollama", _Fake()))
    assert (none.status_code, none.json()["detail"], refused.value.detail) == (404, *["3 held back as quarantined"] * 2)
    lines = [json.loads(x) for x in r.text.splitlines() if x.strip()]
    assert [(x["event"], x["left_out_set_aside"]) for x in lines if x["event"] != "item"] == [("start", 3), ("done", 3)]


def test_a_resumed_run_keeps_the_set_aside_articles_its_search_showed():
    ids = _seed("run" + uuid.uuid4().hex[:10])["ids"]
    with session_scope() as s:
        s.get(Article, ids[0]).quarantined = True
    for resolved, want in ((True, set(ids)), (False, set(ids[1:]))):
        with SessionLocal() as db:
            req = BulkLLMRequest(op="summarize", model="m", article_ids=ids)
            tok, gen, got = prepare_bulk_run(req, db, ("ollama", _Fake()), resolved=resolved)
            start = json.loads(next(gen))
            gen.close()
            tasks.finish(tok)
        assert set(got) == want and start["left_out_set_aside"] == len(ids) - len(want)


def test_a_waiting_run_keeps_the_near_distance_it_was_asked_with(monkeypatch):
    from src.api import search_filters

    req = BulkLLMRequest(op="summarize", query="harbour NEAR fire", scope={})
    monkeypatch.setattr(search_filters, "_near_preference", lambda: 5)
    check_run_scope(req)
    monkeypatch.setattr(search_filters, "_near_preference", lambda: 50)
    assert scoped_search(req)["adv"].near == 5


@pytest.mark.parametrize("body", [
    {"scope": {}}, {"scope": {"filters": {}}}, {"scope": {"filters": {"lang_basis": "asserted"}}},
    {"scope": {"filters": {"include_quarantined": True}}}, {"scope": {"filters": {"provenance": "all", "langs": " , "}}},
    {"query": "  ", "scope": {"expand": True}}, {"scope": {"filters": {"words_min": 0}}},
    {"scope": {"filters": {"langs": ",\t,", "countries": "\n", "source": "\u00a0"}}},
    {"query": "harbour", "scope": {"filters": {"end_date": "9999-12-31"}}},
    {"query": "harbour", "scope": {"filters": {"collected_to": "9999-12-31"}}},
    {"query": "harbour", "language": "fr", "scope": {}}, {"article_ids": [1], "scope": {"filters": {"words_min": 1}}},
    {"query": "harbour", "scope": {"filters": {"sources": "abc"}}},
    {"query": "harbour", "scope": {"filters": {"start_date": "not a day"}}},
])
def test_a_scope_that_chooses_nothing_or_cannot_be_applied_is_refused_at_once(body):
    """Never the whole library, never one filter applied and another not, and never only when a queued run starts."""
    with pytest.raises(HTTPException) as e:
        check_run_scope(BulkLLMRequest(op="summarize", **body))
    assert e.value.status_code == 400
    with TestClient(app) as client:
        assert client.post("/api/llm/bulk/queue", json={"op": "summarize", **body}).status_code == 400
        assert client.post("/api/llm/bulk", json={"op": "summarize", **body}).status_code == 400
        assert client.post("/api/ai/keywords/extract", json=body).status_code == 400
        assert client.post(f"/api/ai/prompts/{_a_prompt()}/run", json=body).status_code == 400
        assert client.post("/api/llm/bulk/queue", json={"op": "summarize", "query": "x", "scope": {"filters": {"nw": 1}}}).status_code == 422


def test_the_queue_keeps_the_scope_and_forgets_it_with_the_run():
    from src.jobs import llm_bulk_queue as lbq

    body = BulkLLMRequest(op="summarize", query="harbour", scope={"near": 4, "sense": ["harbour:Q1"], "filters": {
        "langs": "fr,de", "words_min": 10}}).model_dump()
    clean = lbq._clean_body(body)
    again = BulkLLMRequest(**json.loads(json.dumps(clean)))   # what the run is started from after the queue was stored
    assert again.scope.model_dump() == body["scope"]
    entry = {"body": clean}
    lbq._forget_selection(entry)
    assert "scope" not in entry["body"] and "query" not in entry["body"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_the_page_sends_the_whole_search():
    proc = subprocess.run(["node", str(_ROOT / "tests" / "run_selection_node_test.js")], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and "run_selection_node_test.js: OK" in proc.stdout, proc.stdout + proc.stderr
