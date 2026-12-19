"""Rows 1140/1141 (R1065; sweep row 1134 items 6-7): a run over a search covers every match, or says what it took.

The bulk summarize/translate run and the AI keyword and custom-prompt runs resolve a SEARCH through ``_query_articles``,
whose text search ranks at most ``_MAX_FTS_CANDIDATES`` (patched to 5 here) BEFORE the source/date/language filters. The code
said "uncapped": a broader search ran over what passed the filters among the best matches with nothing said, and a filter
whose matches all sat below the cap answered "No matching articles". Now (src/api/selection_cut.py):

* every match is run when the search WITH its filters matches at most the cap (``wharf`` + source Other below);
* otherwise the run carries ``cut`` ({cap, matching, taken}) on its start and done lines, and the queue keeps it;
* a cut that left nothing is refused in fixed words (``harbor`` + source Other), never "no matching articles";
* an explicit id list or an explicit limit carries none.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

import src.api.main as main_mod
from src.api import selection_cut
from src.database.models import Article, Base, Source
from tests._app_engine import app_sqlite_engine

CAP = 5
FILLER = " ".join(f"filler{i}" for i in range(80))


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
        wire, other = Source(name="Wire", domain="wire.test"), Source(name="Other", domain="other.test")
        s.add_all([wire, other])
        s.flush()
        t0 = datetime(2026, 1, 1)
        n = 0

        def add(src, title, content):
            nonlocal n
            n += 1
            s.add(Article(url=f"https://k/{n}", canonical_url=f"https://k/{n}", source_id=src.id, title=title, content=content,
                          hash=f"k{n:063d}", published_at=t0 + timedelta(days=n), language="en"))

        for i in range(CAP + 4):  # "quay": 9 matches in Wire, past the cap of 5
            add(wire, f"quay {i}", "a quay story " * 3)
        for i in range(3):  # "pier": 3 matches, within it
            add(wire, f"pier {i}", "a pier story " * 3)
        # "wharf": the 5 most relevant are Wire's; Other's 2 rank below them, so the old run over source Other found none.
        for i in range(CAP):
            add(wire, f"wharf {i}", "wharf " * 20)
        for i in range(2):
            add(other, f"note {i}", f"one wharf mention. {FILLER}")
        # "harbor": the same, with 6 of Other's below the cap: more than the cap pass the filter, none among the 5 ranked.
        for i in range(CAP):
            add(wire, f"harbor {i}", "harbor " * 20)
        for i in range(CAP + 1):
            add(other, f"memo {i}", f"one harbor mention. {FILLER}")
        # "dock": 7 matches past the cap; the 5 ranked hold one of Other's, so source Other keeps 1 ranked survivor of 3.
        for i in range(CAP - 1):
            add(wire, f"dock {i}", "dock " * 20)
        add(other, "dock lead", "dock " * 20)
        for i in range(2):
            add(other, f"dock note {i}", f"one dock mention. {FILLER}")
        s.commit()
    monkeypatch.setattr(main_mod, "_MAX_FTS_CANDIDATES", CAP)
    with TS() as session:
        yield session


def _search(query: str, source: str | None = None) -> dict:
    return {"query": query, "source": source, "start_date": None, "end_date": None, "language": None}


def _start_line(db, body: dict) -> tuple[dict, list[int]]:
    from src.api.llm import BulkLLMRequest, prepare_bulk_run

    _tok, gen, ids = prepare_bulk_run(BulkLLMRequest(**body), db, ("ollama", _Fake()))
    start = json.loads(next(gen))  # the start line only: the run itself writes through the app's own store
    gen.close()
    return start, ids


def test_a_bulk_run_over_a_broad_search_says_what_it_took(db):
    start, ids = _start_line(db, {"op": "summarize", "model": "m", "query": "quay"})
    assert start["event"] == "start" and start["total"] == CAP == len(ids)
    assert start["capped"] is True and start["cut"] == {"cap": CAP, "matching": CAP + 4, "taken": CAP}, start


def test_a_filtered_search_whose_matches_fit_runs_over_every_one(db):
    # Before: the 5 ranked were all Wire's, the filter left none, and the run said "No matching articles with content."
    arts, total, cut = selection_cut.resolve_search(db, cap=None, **_search("wharf", "Other"))
    assert cut is None and total == 2 and sorted(a.title for a in arts) == ["note 0", "note 1"]
    start, ids = _start_line(db, {"op": "summarize", "model": "m", "query": "wharf", "source": "Other"})
    assert start["cut"] is None and start["capped"] is False and start["total"] == 2 == len(ids)
    # Unfiltered, the 7 matches pass the cap: the 5 ranked are taken, and said.
    arts, total, cut = selection_cut.resolve_search(db, cap=None, **_search("wharf"))
    assert cut == {"cap": CAP, "matching": CAP + 2, "taken": CAP} and len(arts) == CAP


def test_a_cut_that_leaves_nothing_is_refused_in_its_own_words(db):
    from src.api.ai import _resolve_work

    with pytest.raises(HTTPException) as e:
        _start_line(db, {"op": "summarize", "model": "m", "query": "harbor", "source": "Other"})
    assert e.value.status_code == 422 and e.value.detail == selection_cut.CUT_EMPTY
    with pytest.raises(HTTPException) as e:
        _resolve_work(db, article_ids=None, **_search("harbor", "Other"), cap=None, cut_out={})
    assert e.value.status_code == 422 and e.value.detail == selection_cut.CUT_EMPTY
    # A search nothing matches at all is still "no matching articles".
    with pytest.raises(HTTPException) as e:
        _start_line(db, {"op": "summarize", "model": "m", "query": "zzzunmatched"})
    assert e.value.status_code == 404


def test_the_queue_keeps_the_cut_refusals_words():
    from src.jobs.llm_bulk_queue import _NOTHING_MATCHED, _SEARCH_REFUSED, _start_refusal

    assert _start_refusal(422, selection_cut.CUT_EMPTY) == selection_cut.CUT_EMPTY
    assert _start_refusal(422, selection_cut.CUT_EMPTY_UNCOUNTED) == selection_cut.CUT_EMPTY_UNCOUNTED
    assert _start_refusal(404, _NOTHING_MATCHED) == _NOTHING_MATCHED
    assert _start_refusal(400, "Invalid search query: harbor((") == _SEARCH_REFUSED  # never the search's own words


def test_a_bulk_run_within_the_cap_or_over_listed_ids_says_nothing_of_a_cut(db):
    start, _ids = _start_line(db, {"op": "summarize", "model": "m", "query": "pier"})
    assert start["capped"] is False and start["cut"] is None and start["total"] == 3
    ids = [a.id for a in db.query(Article).filter(Article.title.like("quay%")).all()]
    start, _ = _start_line(db, {"op": "summarize", "model": "m", "article_ids": ids})
    assert start["cut"] is None and start["total"] == len(ids) == CAP + 4  # a listed set runs whole


def test_an_uncountable_search_is_said_as_not_counted(db, monkeypatch):
    real = main_mod._query_articles

    def counting_fails(*a, **kw):
        if kw.get("count_all"):
            raise RuntimeError("cannot count")
        return real(*a, **kw)

    monkeypatch.setattr(main_mod, "_query_articles", counting_fails)
    arts, _total, cut = selection_cut.resolve_search(db, cap=None, **_search("quay"))
    assert cut == {"cap": CAP, "matching": None, "taken": CAP} and len(arts) == CAP
    assert selection_cut.cut_empty_refusal(cut) == selection_cut.CUT_EMPTY_UNCOUNTED
    # Within the cap no count is asked for at all.
    assert selection_cut.resolve_search(db, cap=None, **_search("pier"))[2] is None


def test_a_count_over_segment_files_gives_no_ids_and_keeps_the_ranked_list(db, monkeypatch):
    real = main_mod._query_articles

    def no_ids(*a, **kw):
        kw.pop("ids_out", None)  # the segment path counts without listing ids
        return real(*a, **kw)

    monkeypatch.setattr(main_mod, "_query_articles", no_ids)
    arts, _total, cut = selection_cut.resolve_search(db, cap=None, **_search("wharf", "Other"))
    # Said apart (the matches fit the bound but could not be listed), never run over a set it could not list.
    assert arts == [] and cut == {"cap": CAP, "matching": 2, "taken": 0, "listed": False}
    assert selection_cut.refuses_as_cut(cut) and selection_cut.cut_empty_refusal(cut) == selection_cut.CUT_EMPTY


def test_an_explicit_limit_past_the_text_search_cap_is_said_as_cut(db):
    # A limit the run reached is the caller's bound; above the cap the text search's binds, and is said.
    assert selection_cut.resolve_search(db, cap=CAP, **_search("quay"))[2] is None
    # A limit within the cap that the filters kept the ranked list from reaching: every match runs when they fit it.
    arts, _t, cut = selection_cut.resolve_search(db, cap=3, **_search("wharf", "Other"))
    assert cut is None and len(arts) == 2
    # A limit below the matches, all within the cap: the limit stops the run, not the text search; nothing is cut.
    arts, total, cut = selection_cut.resolve_search(db, cap=1, **_search("wharf", "Other"))
    assert cut is None and total == 2 and [a.title for a in arts] == ["note 1"]
    # A ranked survivor keeps its place first; the rest of the limit comes from the other matches, never twice.
    arts, total, cut = selection_cut.resolve_search(db, cap=2, **_search("dock", "Other"))
    assert cut is None and total == 3 and [a.title for a in arts] == ["dock lead", "dock note 1"]
    # A limit above the text search's cap is the cap's cut, even when every match could be listed.
    _arts, _t, cut = selection_cut.resolve_search(db, cap=CAP + 1, **_search("wharf"))
    assert cut == {"cap": CAP, "matching": CAP + 2, "taken": CAP}
    _arts, _t, cut = selection_cut.resolve_search(db, cap=4, **_search("harbor", "Other"))
    assert cut == {"cap": CAP, "matching": CAP + 1, "taken": 0}
    _arts, _t, cut = selection_cut.resolve_search(db, cap=CAP + 100, **_search("quay"))
    assert cut == {"cap": CAP, "matching": CAP + 4, "taken": CAP}


def test_the_count_runs_under_the_search_counts_deadline(db, monkeypatch):
    from src.database import maintenance

    seen = []
    real = maintenance.statement_deadline

    def spy(session, *, seconds):
        seen.append(seconds)
        return real(session, seconds=seconds)

    monkeypatch.setattr(maintenance, "statement_deadline", spy)
    monkeypatch.setattr(main_mod, "_search_count_deadline_s", lambda: 7.0)
    assert selection_cut.resolve_search(db, cap=None, **_search("quay"))[2]["matching"] == CAP + 4
    assert seen == [7.0]

    def too_slow(*a, **kw):
        if kw.get("count_all"):
            raise maintenance.StatementTimeout("over the deadline")
        return real_q(*a, **kw)

    real_q = main_mod._query_articles
    monkeypatch.setattr(main_mod, "_query_articles", too_slow)
    assert selection_cut.resolve_search(db, cap=None, **_search("quay"))[2] == {"cap": CAP, "matching": None, "taken": CAP}


def test_segment_files_the_count_did_not_read_make_it_not_exact(db, monkeypatch):
    from src.analytics import corpus_files

    monkeypatch.setattr(corpus_files, "read_missed_segments", lambda before: True)
    arts, _t, cut = selection_cut.resolve_search(db, cap=None, **_search("wharf", "Other"))
    assert arts == [] and cut == {"cap": CAP, "matching": None, "taken": 0}


def test_articles_without_content_are_not_called_a_cut(db, monkeypatch):
    # The cut took articles; only their text is missing: the ordinary "no matching articles with content", not the cut's words.
    assert not selection_cut.refuses_as_cut({"cap": CAP, "matching": CAP + 4, "taken": 3})
    assert selection_cut.refuses_as_cut({"cap": CAP, "matching": None, "taken": 0})
    assert not selection_cut.refuses_as_cut(None)


def test_the_ai_runs_resolve_the_same_cut(db):
    from src.api.ai import _resolve_work

    cut: dict = {}
    work = _resolve_work(db, article_ids=None, **_search("quay"), cap=None, cut_out=cut)
    assert len(work) == CAP and cut == {"cap": CAP, "matching": CAP + 4, "taken": CAP}
    cut = {}
    work = _resolve_work(db, article_ids=None, **_search("wharf", "Other"), cap=None, cut_out=cut)
    assert cut == {} and len(work) == 2
    cut = {}
    _resolve_work(db, article_ids=None, **_search("quay"), cap=2, cut_out=cut)  # an explicit bound is not the search's cut
    assert cut == {}


def test_the_keyword_run_puts_the_cut_on_its_start_and_done_lines(db, monkeypatch):
    from src.api import ai
    from src.api.ai import AiExtractRequest

    def fake_extract(work, client, **kw):
        yield {"event": "start", "total": len(work)}
        for w in work:
            yield {"event": "item", "title": w.title}
        yield {"event": "done", "stored": len(work)}

    monkeypatch.setattr(ai, "extract_for_articles", fake_extract)
    monkeypatch.setattr(ai, "detached", lambda gen, tok, name: gen)
    monkeypatch.setattr(ai, "StreamingResponse", lambda it, **kw: it)
    lines = [json.loads(x) for x in ai.extract_keywords(AiExtractRequest(query="quay", model="m"), db, _Fake())]
    cut = {"cap": CAP, "matching": CAP + 4, "taken": CAP}
    assert lines[0]["event"] == "start" and lines[0]["cut"] == cut
    assert lines[-1]["event"] == "done" and lines[-1]["cut"] == cut
    assert all("cut" not in x for x in lines[1:-1])
    lines = [json.loads(x) for x in ai.extract_keywords(AiExtractRequest(query="wharf", source="Other", model="m"), db,
                                                         _Fake())]
    assert all("cut" not in x for x in lines) and lines[0]["total"] == 2


def test_the_queue_keeps_the_cut_on_its_entry():
    import inspect

    from src.jobs import llm_bulk_queue as lbq

    body = inspect.getsource(lbq.LlmBulkQueue._run)
    assert 'if ev == "start" and o.get("cut") is not None:' in body and 'entry["cut"] = o.get("cut")' in body
