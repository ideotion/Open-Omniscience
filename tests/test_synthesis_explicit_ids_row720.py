"""Row 720 (row 409): the synthesis of an explicit article set reads each chosen article in its own corpus file.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

A chosen id a segment holds is the segment's article, whatever the shared file has at that id. While the set is open the
article is read from its segment. While it is closed, or when its file cannot be read, the article is left out and counted
(``left_out_unread``, ``segments_not_read``, ``total_exact: false``): the shared file's row at the same id is another
article and is never given to the model in its place. The synthesis row (``article_analyses``, a shared-file table) is
stored for the shared file's members only, and the response counts the others (``members_not_stored``).
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import HTTPException

from src.database import segment_open, segment_search
from tests import test_segment_schema as _schema
from tests import test_segment_search as _s

data, shared, session, _closed_after = _s.data, _s.shared, _s.session, _s._closed_after
posix_only = _schema.posix_only

#: The response of an explicit set on a store with no segment, key for key and in order (unchanged by row 720).
_KEYS_BEFORE = [
    "kind", "model", "prompt_version", "member_ids", "member_count", "members", "total_matched", "left_out_deleting",
    "total_exact", "truncated", "max_articles", "result", "caveat",
]


class _Fake:
    """The model stub: keeps the prompt it was given and answers a fixed text (no model is ever called)."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate(self, prompt, *, model="m", system=None, options=None, keep_alive=None):
        from src.llm.ollama import GenerationResult

        self.prompts.append(prompt)
        return GenerationResult(model=model, text="FAKE")


def _synth(session, ids: list[int]) -> tuple[dict, str]:
    from src.api.llm import SynthesizeRequest, synthesize_articles

    fake = _Fake()
    out = synthesize_articles(SynthesizeRequest(article_ids=ids, model="m"), db=session, client=fake)
    return out, fake.prompts[0]


def _stored_for(session) -> list[int]:
    from src.database.models import ArticleAnalysis

    return sorted(a for (a,) in session.query(ArticleAnalysis.article_id).filter(ArticleAnalysis.kind == "synthesis"))


@pytest.fixture()
def store(data, session, shared):
    """One shared article, segment 1 (two articles of source 7) and segment 2 (two of source 8), the set open."""
    main_id = _s._shared_article(session, 7, "Harbour report", "harbour figures")
    one, two = _s._two_segments(shared)
    _s._open(data)
    return main_id, one, two


def _shadow(session, main_id: int, at_id: int) -> None:
    """A shared-file article at ``at_id``, an id inside a segment's range: another article under the same number."""
    con = session.connection().connection.driver_connection
    cols = [r[1] for r in con.execute("PRAGMA table_info(articles)").fetchall()]
    vals = dict(zip(cols, con.execute("SELECT * FROM articles WHERE id = ?", (main_id,)).fetchone(), strict=True))
    vals.update(id=at_id, url="https://shadow.test/x", canonical_url="https://shadow.test/x", hash="h-shadow",
                title="SHADOW", content="shadow text")
    con.execute(f"INSERT INTO articles ({','.join(vals)}) VALUES ({','.join('?' * len(vals))})", list(vals.values()))
    session.commit()


def _close(monkeypatch) -> None:
    """The set closed (a lock, a restore or encrypt holding the files) after a registry read that found segments."""
    segment_open.close_all()
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", True)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", False)
    assert segment_search.active() is None and segment_open.segments_closed()


# ------------------------------------------------------------------------------------------------------ the set open


@posix_only
def test_a_chosen_article_held_in_a_segment_is_used(store, session):
    main_id, one, two = store
    d, prompt = _synth(session, [two[0], main_id, one[0]])
    assert d["member_ids"] == [main_id, one[0], two[0]] and d["member_count"] == 3 and d["total_matched"] == 3
    assert [m["title"] for m in d["members"]] == ["Harbour report", "Harbour cranes", "Harbour pilots"]
    assert [m["source"] for m in d["members"]] == ["Seven", "Seven", "eight"], "the source row is the shared file's"
    assert "harbour harbour harbour cranes" in prompt and "the harbour pilots" in prompt
    assert d["total_exact"] is True and "segments_not_read" not in d and "left_out_unread" not in d


@posix_only
def test_the_synthesis_row_is_stored_for_shared_file_members_only(store, session):
    """``article_analyses`` is a shared-file table keyed to the shared file's articles: no row is written under a segment
    article's number (it would name no article there, or another one), and the response counts them."""
    main_id, one, two = store
    d, _prompt = _synth(session, [main_id, one[0], two[0]])
    assert _stored_for(session) == [main_id] and d["members_not_stored"] == 2


@posix_only
def test_the_shared_row_at_an_id_a_segment_holds_is_not_the_chosen_article(store, session):
    main_id, one, _two = store
    _shadow(session, main_id, one[0])
    d, prompt = _synth(session, [main_id, one[0]])
    assert [m["title"] for m in d["members"]] == ["Harbour report", "Harbour cranes"]
    assert "shadow text" not in prompt and "SHADOW" not in prompt
    assert _stored_for(session) == [main_id], "nothing is stored on the other article under that number"
    assert d["total_exact"] is True and "left_out_unread" not in d


@posix_only
def test_a_segment_that_cannot_be_read_is_reported(store, session, monkeypatch):
    from tests import test_segment_analysis_4f3b as _b

    main_id, one, two = store
    _shadow(session, main_id, two[0])
    _b._without(2, monkeypatch)
    d, prompt = _synth(session, [main_id, one[0], two[0], two[1]])
    assert d["member_ids"] == [main_id, one[0]] and d["total_matched"] == 4
    assert d["left_out_unread"] == 2 and d["segments_not_read"] == 1 and d["total_exact"] is False
    assert "SHADOW" not in prompt and "the harbour pilots" not in prompt


@posix_only
def test_a_segment_failing_while_its_rows_load_is_reported(store, session, monkeypatch):
    """The ids were placed, then segment 2 fails on the row read itself."""
    main_id, one, two = store
    real = segment_search.load_rows

    def drop_two(db, seg_set, ids_by_seg, **kw):
        rows, missed = real(db, seg_set, {s: v for s, v in ids_by_seg.items() if s != 2}, **kw)
        return rows, sorted({*missed, *([2] if ids_by_seg.get(2) else [])})

    monkeypatch.setattr(segment_search, "load_rows", drop_two)
    d, _prompt = _synth(session, [main_id, one[0], two[0]])
    assert d["member_ids"] == [main_id, one[0]]
    assert d["left_out_unread"] == 1 and d["segments_not_read"] == 1 and d["total_exact"] is False


@posix_only
def test_a_segment_article_of_a_source_being_deleted_is_left_out_and_counted(store, session):
    from src.analytics.quarantine_scope import _INTENT_PREFIX
    from src.database.models import DerivedMeta

    main_id, one, two = store
    session.add(DerivedMeta(key=f"{_INTENT_PREFIX}8", value="{}"))
    session.commit()
    d, prompt = _synth(session, [main_id, one[0], two[0]])
    assert d["member_ids"] == [main_id, one[0]] and d["left_out_deleting"] == 1 and "the harbour pilots" not in prompt
    assert "left_out_unread" not in d and d["total_exact"] is True


@posix_only
def test_a_stand_in_held_in_a_segment_is_no_member(store, session, data):
    from src.database.stand_in import ARTICLE_HASH_PREFIX

    main_id, one, _two = store
    con = sqlite3.connect(next(data.rglob("seg-1.db")))
    con.execute("UPDATE articles SET hash = ? WHERE id = ?", (ARTICLE_HASH_PREFIX + "12)", one[1]))
    con.commit()
    con.close()
    d, prompt = _synth(session, [main_id, *one])
    assert d["member_ids"] == [main_id, one[0]] and "rail only" not in prompt and "left_out_unread" not in d


# ---------------------------------------------------------------------------------------------------- the set closed


@posix_only
def test_while_the_set_is_closed_the_shared_row_is_not_substituted(store, session, monkeypatch):
    """A chosen id inside a registered segment's range cannot be placed while the set is closed: it is left out and counted.
    The shared file's row at that number is never used for it."""
    main_id, one, two = store
    _shadow(session, main_id, one[0])
    _close(monkeypatch)
    d, prompt = _synth(session, [main_id, one[0], two[0]])
    assert d["member_ids"] == [main_id] and d["total_matched"] == 3
    assert d["left_out_unread"] == 2 and d["segments_not_read"] == 1 and d["total_exact"] is False
    assert "SHADOW" not in prompt and "shadow text" not in prompt
    assert _stored_for(session) == [main_id]


@posix_only
def test_while_the_set_is_closed_an_id_below_every_segment_stays_exact(store, session, monkeypatch):
    main_id, _one, _two = store
    _close(monkeypatch)
    d, _prompt = _synth(session, [main_id])
    assert list(d) == _KEYS_BEFORE and d["member_ids"] == [main_id] and d["total_exact"] is True


@posix_only
def test_while_the_set_is_closed_a_set_of_segment_ids_alone_reaches_no_model(store, session, monkeypatch):
    main_id, one, _two = store
    _shadow(session, main_id, one[0])
    _close(monkeypatch)
    from src.api.llm import SynthesizeRequest, synthesize_articles

    fake = _Fake()
    with pytest.raises(HTTPException) as exc:
        synthesize_articles(SynthesizeRequest(article_ids=[one[0]], model="m"), db=session, client=fake)
    assert exc.value.status_code == 404 and fake.prompts == []


# ------------------------------------------------------------------------------------------------------- no segment


def test_without_segments_the_answer_and_the_read_are_the_ones_before(data, session, shared, monkeypatch):
    from src.analytics import corpus_files
    from src.database import segment_delete

    # a store whose last registry read found no segment (an earlier test's open set leaves the process flag set)
    monkeypatch.setattr(segment_open, "_LAST_HAD_SEGMENTS", False)
    monkeypatch.setattr(segment_open, "_REGISTRY_UNREAD", False)
    called: list[str] = []
    monkeypatch.setattr(corpus_files, "locate", lambda *a, **k: called.append("locate"))
    monkeypatch.setattr(segment_search, "load_rows", lambda *a, **k: called.append("load_rows"))
    monkeypatch.setattr(segment_delete, "segments_to_reach", lambda *a, **k: called.append("registry"))
    a = _s._shared_article(session, 7, "Harbour report", "harbour figures")
    b = _s._shared_article(session, 8, "Rail report", "rail figures")
    d, _prompt = _synth(session, [b, a, 999])
    assert list(d) == _KEYS_BEFORE, "no new key on a store without segments"
    assert d["member_ids"] == [a, b] and d["total_matched"] == 3 and d["total_exact"] is True
    assert _stored_for(session) == [a, b] and called == []
