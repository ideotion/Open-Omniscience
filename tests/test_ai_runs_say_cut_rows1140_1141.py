"""Rows 1140/1141 (R1065; sweep row 1134 items 6-7): a run over a search says when it took only its best matches.

The bulk summarize/translate run and the AI keyword and custom-prompt runs resolve a SEARCH through ``_query_articles``,
whose text search ranks at most ``_MAX_FTS_CANDIDATES`` (patched to 5 here). The code said "uncapped" and a broader search
ran over the best matches with nothing said. Now the runs carry ``cut`` ({cap, matching}) on their start and done lines, the
queue keeps it on its entry, and an explicit id list or a search within the cap carries none.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

import src.api.main as main_mod
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

CAP = 5


class _Fake:
    def is_available(self) -> bool:
        return True

    def generate(self, prompt, *, model="m", system=None, options=None, keep_alive=None):
        from src.llm.ollama import GenerationResult

        return GenerationResult(model=model, text="OUT")


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from src.config import kv_store
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts
    from src.database.fts_norm import install_pool_hook

    install_pool_hook()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)
    with TS() as s:
        src = Source(name="Wire", domain="wire.test")
        s.add(src)
        s.flush()
        t0 = datetime(2026, 1, 1)
        for i in range(CAP + 4):  # "quay": 9 matches, past the cap of 5
            s.add(Article(url=f"https://k/{i}", canonical_url=f"https://k/{i}", source_id=src.id, title=f"quay {i}",
                          content="a quay story " * 3, hash=f"k{i:063d}", published_at=t0 + timedelta(days=i), language="en"))
        for i in range(3):  # "pier": 3 matches, within it
            s.add(Article(url=f"https://p/{i}", canonical_url=f"https://p/{i}", source_id=src.id, title=f"pier {i}",
                          content="a pier story " * 3, hash=f"p{i:063d}", published_at=t0 + timedelta(days=i), language="en"))
        s.commit()
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", CAP)
    with TS() as session:
        yield session


def _start_line(db, body: dict) -> tuple[dict, list[str]]:
    from src.api.llm import BulkLLMRequest, prepare_bulk_run

    _tok, gen, ids = prepare_bulk_run(BulkLLMRequest(**body), db, ("ollama", _Fake()))
    start = json.loads(next(gen))  # the start line only: the run itself writes through the app's own store
    gen.close()
    return start, ids


def test_a_bulk_run_over_a_broad_search_says_it_took_the_best_matches(db):
    start, ids = _start_line(db, {"op": "summarize", "model": "m", "query": "quay"})
    assert start["event"] == "start" and start["total"] == CAP == len(ids)
    assert start["capped"] is True and start["cut"] == {"cap": CAP, "matching": CAP + 4}, start
    import inspect

    from src.api import llm

    # The done line says it too (read from the source: the run writes through the app's own store, not this test's).
    assert '"left_out_deleting": left_out_deleting + left_now, "cut": cut})' in inspect.getsource(llm.prepare_bulk_run)


def test_a_bulk_run_within_the_cap_or_over_listed_ids_says_nothing_of_a_cut(db):
    start, _ids = _start_line(db, {"op": "summarize", "model": "m", "query": "pier"})
    assert start["capped"] is False and start["cut"] is None and start["total"] == 3
    ids = [a.id for a in db.query(Article).filter(Article.title.like("quay%")).all()]
    start, _ = _start_line(db, {"op": "summarize", "model": "m", "article_ids": ids})
    assert start["cut"] is None and start["total"] == len(ids) == CAP + 4  # a listed set runs whole


def test_an_uncountable_search_is_said_as_not_counted(db, monkeypatch):
    from src.api import selection_cut

    real = main_mod._query_articles

    def counting_fails(*a, **kw):
        if kw.get("count_all"):
            raise RuntimeError("cannot count")
        return real(*a, **kw)

    monkeypatch.setattr(main_mod, "_query_articles", counting_fails)
    assert selection_cut.cut_of(db, {"cap": CAP}, query="quay", source=None, start_date=None, end_date=None,
                                language=None) == {"cap": CAP, "matching": None}
    assert selection_cut.cut_of(db, {}, query="quay", source=None, start_date=None, end_date=None, language=None) is None


def test_the_ai_runs_resolve_the_same_cut(db):
    from src.api.ai import _resolve_work

    sel = {"article_ids": None, "query": "quay", "source": None, "language": None, "start_date": None, "end_date": None}
    cut: dict = {}
    work = _resolve_work(db, **sel, cap=None, cut_out=cut)
    assert len(work) == CAP and cut == {"cap": CAP, "matching": CAP + 4}
    cut = {}
    _resolve_work(db, **{**sel, "query": "pier"}, cap=None, cut_out=cut)
    assert cut == {}
    cut = {}
    _resolve_work(db, **sel, cap=2, cut_out=cut)  # an explicit bound the caller chose is not the search's cut
    assert cut == {}


def test_the_ai_endpoints_put_the_cut_on_their_start_and_done_lines():
    import inspect

    from src.api import ai

    src = inspect.getsource(ai)
    assert src.count("cut_out=cut,") == 2, "both the keyword extract and the custom-prompt run pass the cut through"
    assert src.count('event.get("event") in ("start", "done")') == 2
    assert src.count('event = {**event, "cut": cut}') == 2


def test_the_queue_keeps_the_cut_on_its_entry():
    import inspect

    from src.jobs import llm_bulk_queue as lbq

    body = inspect.getsource(lbq.LlmBulkQueue._run)
    assert 'if ev == "start" and o.get("cut") is not None:' in body and 'entry["cut"] = o.get("cut")' in body
