"""Rows 1121, 1122, 1124 (regression audit 2026-12-18, G-1, G-2, G-4): exclusions the search could not run.

* 1121: exclusions written inside brackets or an OR ("(-a) (-b)", "(NOT a) AND (NOT b)", "-a OR -b", "c OR -a") listed the
  whole corpus or silently lost the exclusion, because row 1030's refusal looked at the top level only. A group made only of
  exclusions inside an AND now applies them to that AND; one inside an OR, or excluded itself, is refused.
* 1122: the exclusions-only refusal is marked a translation key, so every surface shows it in the reader's language.
* 1124: the Wikipedia dump search answers an exclusions-only query with a reason, never a silent empty list.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.api.main import app
from src.database import fts
from src.database.fts import (
    SearchQueryError,
    build_match,
    ensure_fts,
    is_exclusions_only,
    parse_query,
)
from src.database.models import Article, Base, Source
from src.database.session import get_db
from src.wiki import dump_index
from tests._app_engine import app_sqlite_engine


@pytest.mark.parametrize("query", ["(NOT a) AND (NOT b)", "(-a) (-b)", "(-a)", "((NOT a))"])
def test_bracketed_exclusions_alone_are_exclusions_only(query):
    assert is_exclusions_only(query), query
    assert build_match(query, grammar=True) is None


@pytest.mark.parametrize("query", ["-a OR -b", "c OR -a", "(NOT a) OR c", "c OR (d -a) OR -b", "NOT (-a)", "-(NOT a)"])
def test_an_exclusion_that_cannot_be_run_is_refused_never_dropped(query):
    with pytest.raises(SearchQueryError):
        parse_query(query, grammar=True)
    with pytest.raises(SearchQueryError):
        build_match(query)  # the plain grammar (the Wikipedia dump index) refuses it the same way


@pytest.mark.parametrize(
    ("query", "match"),
    [
        ("(-a) c", '("c") NOT ("a")'),
        ("c (NOT a) (-b)", '("c") NOT ("a" OR "b")'),
        ("(-a) c -d", '("c") NOT ("a" OR "d")'),
    ],
)
def test_bracketed_exclusions_beside_a_word_exclude(query, match):
    assert build_match(query, grammar=True) == match


@pytest.mark.parametrize(
    "query",
    [
        "climate", "a -b", "(a OR b) -c", "a (b -c)", "a OR b", "NOT x y", '"a phrase" -"other one"', "NEAR(a b) -c",
        "(a b) OR (c d)", "x OR (y -z)", "c -(a -b)", "author:x c -d", "harb* -port",
    ],
)
def test_every_other_query_keeps_its_match(query, monkeypatch):
    """The lifting returns the same tree for any query without these shapes: the MATCH is the one before it."""
    lifted = build_match(query, grammar=True)
    monkeypatch.setattr(fts, "_lift_exclusions", lambda node: node)
    assert build_match(query, grammar=True) == lifted
    plain = build_match(query)
    assert build_match(query) == plain  # the plain grammar (the dump index) too


@pytest.fixture()
def client(tmp_path):
    engine = app_sqlite_engine(tmp_path / "api.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    ensure_fts(engine)
    session_factory = sessionmaker(bind=engine, future=True)
    with session_factory() as s:
        src = Source(name="Alpha", domain="alpha.example")
        s.add(src)
        s.flush()
        texts = ["apple banana", "apple cherry", "banana cherry", "durian"]
        s.add_all([
            Article(url=f"https://alpha.example/{i}", canonical_url=f"https://alpha.example/{i}", source_id=src.id,
                    title=t, content=t, hash=str(i).ljust(64, "0"), language="en")
            for i, t in enumerate(texts, 1)
        ])
        s.commit()

    def _override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def _titles(resp) -> set[str]:
    return {r["title"] for r in resp.json()["results"]}


@pytest.mark.parametrize("query", ["(NOT apple) AND (NOT banana)", "(-apple) (-banana)"])
def test_the_list_refuses_bracketed_exclusions_alone_in_the_readers_language(client, query):
    got = client.get("/api/articles", params={"query": query})
    assert got.status_code == 400, got.text
    detail = got.json()["detail"]
    assert detail["code"] == "exclusions_only" and detail["i18n"] is True  # row 1122: a key the client translates
    assert detail["error"] == fts.EXCLUSIONS_ONLY_NOTICE


@pytest.mark.parametrize("query", ["-apple OR -banana", "durian OR -apple"])
def test_the_list_refuses_an_or_of_exclusions_instead_of_listing_everything(client, query):
    got = client.get("/api/articles", params={"query": query})
    assert got.status_code == 400, got.text


def test_a_bracketed_exclusion_beside_a_word_is_applied(client):
    got = client.get("/api/articles", params={"query": "(-banana) cherry"})
    assert got.status_code == 200, got.text
    assert _titles(got) == {"apple cherry"}  # "banana cherry" excluded; before, the exclusion was dropped


def test_the_exclusions_only_refusal_is_a_translated_key_in_every_language():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "src" / "static" / "locales"
    for f in sorted(root.glob("*.json")):
        assert fts.EXCLUSIONS_ONLY_NOTICE in json.loads(f.read_text(encoding="utf-8")), f.name


def _dump_index(tmp_path):
    path = tmp_path / "dump.db"
    conn = dump_index._open(path)
    conn.executemany(
        "INSERT INTO dump_pages (title, body, wiki, pageid) VALUES (?, ?, ?, ?)",
        [("Foo", "foo bar", "enwiki", 1), ("Bar", "bar only", "enwiki", 2)],
    )
    conn.commit()
    conn.close()
    return path


@pytest.mark.parametrize("query", ["-foo", "NOT foo", "(-foo)"])
def test_the_dump_search_says_why_an_exclusions_only_query_lists_nothing(tmp_path, query):
    out = dump_index.search(query, index_file=_dump_index(tmp_path))
    assert out["items"] == [] and out["reason"] == "exclusions-only", out


def test_the_dump_search_still_excludes_beside_a_word_and_refuses_an_or_of_exclusions(tmp_path):
    path = _dump_index(tmp_path)
    assert [i["title"] for i in dump_index.search("bar -foo", index_file=path)["items"]] == ["Bar"]
    out = dump_index.search("bar OR -foo", index_file=path)
    assert out["items"] == [] and out["reason"] == "exclusion-shape" and out["detail"] == fts.EXCLUSIONS_IN_OR, out
    assert "reason" not in dump_index.search("!!!", index_file=path)  # nothing typed to look for: no reason invented


def test_the_dump_ui_names_the_exclusions_only_reason():
    from pathlib import Path

    js = (Path(__file__).resolve().parent.parent / "src" / "static" / "app-map.js").read_text(encoding="utf-8")
    assert 'reason === "exclusions-only"' in js
    assert 'reason === "exclusion-shape"' in js


@pytest.mark.parametrize("query", ["-apple OR -banana", "NOT (-apple)"])
def test_the_list_refusal_of_an_exclusion_shape_is_a_translated_key(client, query):
    got = client.get("/api/articles", params={"query": query})
    assert got.status_code == 400, got.text
    detail = got.json()["detail"]
    assert detail["code"] == fts.EXCLUSION_SHAPE_CODE and detail["i18n"] is True
    assert detail["error"] in (fts.EXCLUSIONS_IN_OR, fts.EXCLUSION_OF_EXCLUSIONS)


def test_both_exclusion_shape_sentences_are_keys_in_every_language():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "src" / "static" / "locales"
    for f in sorted(root.glob("*.json")):
        keys = json.loads(f.read_text(encoding="utf-8"))
        assert fts.EXCLUSIONS_IN_OR in keys and fts.EXCLUSION_OF_EXCLUSIONS in keys, f.name


def test_the_exclusion_shape_error_is_a_search_query_error():
    with pytest.raises(fts.ExclusionShapeError):
        parse_query("-a OR -b", grammar=True)
    assert issubclass(fts.ExclusionShapeError, SearchQueryError)  # older callers still refuse it


@pytest.mark.parametrize("query", ["-apple OR -banana", "durian OR -apple"])
def test_the_omnibar_never_retries_an_exclusion_shape_as_a_phrase(client, query):
    """A phrase retry of "-apple OR -banana" would find the very words excluded; the omnibar answers nothing instead."""
    from src.api.search_omni import _fts_hits

    db = next(app.dependency_overrides[get_db]())
    try:
        assert _fts_hits(db, query) == ([], query, False)
    finally:
        db.close()


@pytest.mark.parametrize(
    ("query", "fields", "match"),
    [
        ("(NOT author:x) c", [("author", True)], '"c"'),
        ("(-author:x) (-tag:y) c", [("author", True), ("tag", True)], '"c"'),
        ("author:x (-a) c", [("author", False)], '("c") NOT ("a")'),
    ],
)
def test_field_filters_beside_bracketed_exclusions(query, fields, match):
    """Field shapes: a bracketed negated field filter stays a negated SQL condition, and a bracketed word exclusion beside a
    field filter is lifted to the words it sits with, never dropped."""
    parsed = parse_query(query, grammar=True)
    assert [(f.field, f.negated) for f in parsed.fields] == fields
    assert build_match(query, grammar=True) == match


def test_a_watch_with_an_exclusion_shape_is_refused_when_saved(client):
    got = client.post("/api/watches", json={"name": "w", "query": "climate OR -coal", "threshold": 3, "window_days": 7})
    assert got.status_code == 422, got.text
    detail = got.json()["detail"]
    assert detail["code"] == "exclusion_shape" and detail["i18n"] is True and detail["error"] == fts.EXCLUSIONS_IN_OR
    ok = client.post("/api/watches", json={"name": "w", "query": "climate -coal", "threshold": 3, "window_days": 7})
    assert ok.status_code == 200, ok.text
    bad = client.patch(f"/api/watches/{ok.json()['id']}", json={"query": "NOT (-coal)"})
    assert bad.status_code == 422 and bad.json()["detail"]["error"] == fts.EXCLUSION_OF_EXCLUSIONS, bad.text


def test_the_dump_search_answers_a_query_that_does_not_parse_with_a_reason(tmp_path):
    """Before, an unbalanced bracket raised out of the dump search (a 500); it now answers search-error."""
    out = dump_index.search("(foo", index_file=_dump_index(tmp_path))
    assert out["items"] == [] and out["reason"] == "search-error", out


def test_a_watch_saved_before_with_an_exclusion_shape_is_marked_on_its_row(client):
    """A watch stored before 0.7 with such a query now fails every pass; its row says so instead of looking evaluated."""
    from src.database.models import Watch

    db = next(app.dependency_overrides[get_db]())
    try:
        db.add(Watch(name="old", query="climate OR -coal", threshold=3, window_days=7, enabled=True))
        db.add(Watch(name="fine", query="climate -coal", threshold=3, window_days=7, enabled=True))
        db.commit()
    finally:
        db.close()
    got = client.get("/api/watches")
    assert got.status_code == 200, got.text
    rows = {w["name"]: w for w in got.json()["watches"]}
    assert rows["old"]["query_refused"] == fts.EXCLUSIONS_IN_OR
    assert "query_refused" not in rows["fine"]


def test_a_pathological_stored_watch_query_never_breaks_the_watch_list(client):
    from src.database.models import Watch

    db = next(app.dependency_overrides[get_db]())
    try:
        db.add(Watch(name="deep", query="(" * 2000 + "a" + ")" * 2000, threshold=3, window_days=7, enabled=True))
        db.commit()
    finally:
        db.close()
    got = client.get("/api/watches")
    assert got.status_code == 200, got.text


def test_the_ui_shows_an_exclusion_shape_as_a_refusal_and_marks_a_refused_watch():
    import json
    from pathlib import Path

    static = Path(__file__).resolve().parent.parent / "src" / "static"
    analysis = (static / "app-analysis.js").read_text(encoding="utf-8")
    assert 'e.detail.code === "exclusion_shape"' in analysis  # refusal text, and no "Search failed" toast
    insights = (static / "app-insights.js").read_text(encoding="utf-8")
    assert "w.query_refused" in insights
    key = "This watch cannot run its query, so it never fires. Edit it:"
    saved_key = "This saved search cannot run its query, so opening it is refused. Edit it:"
    assert saved_key in insights
    dump_key = "This query is made only of exclusions (NOT … or -word), so it names nothing to look for. Add a word to find."
    for f in sorted((static / "locales").glob("*.json")):
        keys = json.loads(f.read_text(encoding="utf-8"))
        assert key in keys and saved_key in keys and dump_key in keys, f.name


def test_the_ai_prompt_run_reads_an_object_refusal_through_the_shared_reader():
    """#2743 second read: the AI prompt run panel showed an exclusion_shape / query_too_complex refusal (an object
    detail) as "[object Object]"; it now reads an object detail through ``_apiErrorMessage``."""
    import re
    from pathlib import Path

    analysis = (Path(__file__).resolve().parent.parent / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    body = analysis[analysis.index("const resp = await fetch(url, {"):]
    body = body[: body.index("run.task = resp.headers.get")]
    assert re.search(r'typeof j\.detail === "object"\)\s*\?\s*_apiErrorMessage\(j, resp\)', body)
    assert "if (j.detail) detail = j.detail;" not in body
