"""Row 542 (R856 (4)): an article of a source whose delete has started and not finished never reaches the model.

The synthesis's query path already leaves those articles out through the search gate (``fts._user_gate``). Its explicit-id
path (``article_ids``: a Home card's ids, the members picked in the analysis window) and the bulk summarize/translate run's
explicit-id path read the ids as given, so a selection made before a delete started still sent the leaving source's articles
to the model. Both now drop them and count them (``left_out_deleting``), never naming them.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.database import segment_delete
from src.database.models import Article, DerivedMeta
from src.database.session import session_scope
from tests.test_llm_api import _FakeOllama, _ndjson, _override, _seed_article
from tests.test_llm_api import teardown_function as _llm_teardown


def teardown_function(fn):
    _llm_teardown(fn)


@pytest.fixture
def leaving():
    """Two articles of a source whose delete is open, one of another source; the intent removed afterwards."""
    kept = _seed_article()
    going = [_seed_article(), _seed_article()]
    with session_scope() as s:
        a = s.get(Article, going[0])
        sid = a.source_id
        s.query(Article).filter(Article.id == going[1]).update({"source_id": sid})
        key = segment_delete.INTENT_PREFIX + str(sid)
        s.add(DerivedMeta(key=key, value=json.dumps({"v": 2, "source": sid, "segments": [], "shifts": {}})))
    try:
        yield kept, going
    finally:
        with session_scope() as s:
            s.query(DerivedMeta).filter(DerivedMeta.key == key).delete()


def test_a_synthesis_of_picked_ids_leaves_out_a_source_with_an_open_delete(leaving):
    kept, going = leaving
    fake = _FakeOllama()
    _override(fake)
    with TestClient(app) as client:
        r = client.post("/api/llm/synthesize", json={"article_ids": [kept, *going]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["member_ids"] == [kept]
    assert body["left_out_deleting"] == 2
    assert len(fake.calls) == 1 and "[2]" not in fake.calls[0][0], "only the kept article reached the model"


def test_a_synthesis_of_only_leaving_ids_reaches_no_model(leaving):
    _kept, going = leaving
    fake = _FakeOllama()
    _override(fake)
    with TestClient(app) as client:
        r = client.post("/api/llm/synthesize", json={"article_ids": going})
    assert r.status_code == 404
    assert fake.calls == []


def test_with_no_delete_open_nothing_is_left_out():
    ids = [_seed_article(), _seed_article()]
    _override(_FakeOllama())
    with TestClient(app) as client:
        body = client.post("/api/llm/synthesize", json={"article_ids": ids}).json()
    assert body["member_ids"] == sorted(ids) and body["left_out_deleting"] == 0


def test_a_bulk_run_of_picked_ids_leaves_out_a_source_with_an_open_delete(leaving, tmp_path, monkeypatch):
    import src.config.app_settings as aps

    monkeypatch.setattr(aps, "_settings_path", lambda: tmp_path / "s.json")
    kept, going = leaving
    fake = _FakeOllama()
    _override(fake)
    with TestClient(app) as client:
        r = client.post("/api/llm/bulk", json={"op": "summarize", "article_ids": [kept, *going]})
    assert r.status_code == 200, r.text
    events = _ndjson(r.text)
    assert events[0]["event"] == "start" and events[0]["total"] == 1 and events[0]["left_out_deleting"] == 2
    items = [e for e in events if e["event"] == "item"]
    assert [i["article_id"] for i in items] == [kept]
    assert len(fake.calls) == 1


# ---------------------------------------------------------------- row 575: a delete opened while a bulk run is going


class _OpensADeleteOnFirstCall(_FakeOllama):
    """Answers like the fake model, and on its first call opens a delete of ``source_id`` (as a user would mid-run)."""

    def __init__(self, source_id: int):
        super().__init__()
        self._source_id = source_id

    def generate(self, prompt, **kw):
        if not self.calls:
            with session_scope() as s:
                s.add(DerivedMeta(key=segment_delete.INTENT_PREFIX + str(self._source_id),
                                  value=json.dumps({"v": 2, "source": self._source_id, "segments": [], "shifts": {}})))
        return super().generate(prompt, **kw)


def test_a_delete_opened_mid_run_leaves_out_what_is_still_to_be_sent(tmp_path, monkeypatch):
    import src.config.app_settings as aps

    monkeypatch.setattr(aps, "_settings_path", lambda: tmp_path / "s.json")
    first = _seed_article()
    later = [_seed_article(), _seed_article()]
    with session_scope() as s:
        sid = s.get(Article, later[0]).source_id
        s.query(Article).filter(Article.id == later[1]).update({"source_id": sid})
    fake = _OpensADeleteOnFirstCall(sid)
    _override(fake)
    try:
        with TestClient(app) as client:
            r = client.post("/api/llm/bulk", json={"op": "summarize", "article_ids": [first, *later]})
        assert r.status_code == 200, r.text
        events = _ndjson(r.text)
        assert events[0]["event"] == "start" and events[0]["left_out_deleting"] == 0, "nothing was leaving at the start"
        items = [e for e in events if e["event"] == "item"]
        assert [(i["article_id"], i["status"]) for i in items] == [(first, "stored"), (later[0], "skipped"), (later[1], "skipped")]
        assert all(i.get("source_deleting") is True and "reason" not in i for i in items[1:]), "a flag, never English text"
        assert len(fake.calls) == 1, "only the article sent before the delete opened reached the model"
        done = events[-1]
        assert done["event"] == "done" and done["stored"] == 1 and done["skipped"] == 2 and done["left_out_deleting"] == 2
    finally:
        with session_scope() as s:
            s.query(DerivedMeta).filter(DerivedMeta.key == segment_delete.INTENT_PREFIX + str(sid)).delete()
