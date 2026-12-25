"""Row 1198: a search of many "(" ran the recursive-descent parser out of Python's stack (a RecursionError, so a 500),
and no search route bounded the query's length. A query longer than ``QUERY_MAX_CHARS`` or nesting brackets deeper than
``QUERY_MAX_DEPTH`` is now a named refusal: a 422 whose sentence is a translation key (x12). The bound holds in the parser
itself as well as at the API layer, so a route that never checks still refuses rather than failing.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from src.api.main import app
from src.api.search_refusal import refuse_query_limits, search_query_http_error
from src.database import fts
from src.database.fts import (
    QUERY_MAX_CHARS,
    QUERY_MAX_DEPTH,
    QUERY_TOO_DEEP,
    QUERY_TOO_LONG,
    QueryTooComplexError,
    SearchQueryError,
    build_match,
    ensure_fts,
    parse_query,
)
from src.database.models import Article, Base, Source
from src.database.session import get_db
from src.wiki import dump_index
from tests._app_engine import app_sqlite_engine
from tests.node_program import node_file

_ROOT = Path(__file__).resolve().parent.parent


def _nested(depth: int, word: str = "apple") -> str:
    return "(" * depth + word + ")" * depth


def test_five_hundred_open_brackets_are_a_named_refusal_not_a_recursion_error():
    """The reported query. Before the fix this raised RecursionError from the parser."""
    for grammar in (True, False):
        with pytest.raises(QueryTooComplexError) as got:
            parse_query("(" * 500, grammar=grammar)
        assert str(got.value) == QUERY_TOO_DEEP


def test_the_depth_bound_is_exact():
    assert build_match(_nested(QUERY_MAX_DEPTH), grammar=True) == '"apple"'
    with pytest.raises(QueryTooComplexError):
        parse_query(_nested(QUERY_MAX_DEPTH + 1), grammar=True)


def test_the_length_bound_is_exact():
    assert parse_query("a" * QUERY_MAX_CHARS, grammar=True).ast is not None
    with pytest.raises(QueryTooComplexError) as got:
        parse_query("a" * (QUERY_MAX_CHARS + 1), grammar=True)
    assert str(got.value) == QUERY_TOO_LONG


def test_brackets_inside_quotes_are_text_not_nesting():
    assert parse_query('"' + "(" * 100 + ' apple"', grammar=True).ast is not None


def test_the_parser_holds_the_bound_without_the_text_check():
    """The bound is the parser's own, whatever a caller checked first (an unbalanced quote hides brackets from the scan)."""
    tokens = fts._tokenize(_nested(QUERY_MAX_DEPTH + 8), True)
    with pytest.raises(QueryTooComplexError):
        fts._Parser(tokens, True).parse()
    fts.check_query_limits('"' + _nested(QUERY_MAX_DEPTH + 8))  # the scan sees only quoted text here ...
    with pytest.raises(QueryTooComplexError):
        parse_query('"' + _nested(QUERY_MAX_DEPTH + 8), grammar=True)  # ... and the parser still refuses


def test_the_refusal_is_a_search_query_error():
    assert issubclass(QueryTooComplexError, SearchQueryError)  # every older catch site still refuses it


def test_the_length_sentence_names_its_bound():
    assert f"{QUERY_MAX_CHARS:,}" in QUERY_TOO_LONG
    # SQLite's own MATCH parser can refuse well inside QUERY_MAX_DEPTH, so the depth sentence promises no number.
    assert not any(ch.isdigit() for ch in QUERY_TOO_DEEP)


#: Shapes of one typed bracket level; some cost SQLite's FTS5 parser several stack entries a level (measured: the last
#: overflowed at 11 typed levels, "a (w OR" at 17, plain brackets never inside the typed bound).
_SHAPES = ["a{i} (", "w{i} OR (", "a{i} -(", "a{i} NOT (b{i} OR ", "a{i} (w{i} OR ", "a{i} OR b{i} (c{i} OR -d{i} ",
           "NEAR(a{i} b{i}) (w{i} OR ", "x{i}* (w{i} OR ", "a{i} (b{i} OR c{i} OR d{i} -("]


def _shape(p: str, n: int) -> str:
    body = "".join(p.format(i=i) for i in range(n)) + "apple"
    return body + ")" * (body.count("(") - body.count(")"))


@pytest.mark.parametrize("shape", _SHAPES)
def test_no_shape_inside_the_typed_bound_reaches_sqlite_unreadable(shape):
    """Every query either renders to a MATCH SQLite's FTS5 parser reads, or is refused by name before it runs."""
    import sqlite3

    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(title, content)")
    except sqlite3.OperationalError:
        pytest.skip("this sqlite3 has no FTS5")
    refused = 0
    for n in range(1, QUERY_MAX_DEPTH + 1):
        for expand in (None, lambda term: [term + "x", term + "y"]):
            try:
                m = build_match(_shape(shape, n), expand=expand, grammar=True)
            except QueryTooComplexError as exc:
                assert str(exc) == QUERY_TOO_DEEP
                refused += 1
                continue
            con.execute("SELECT rowid FROM t WHERE t MATCH ?", (m,)).fetchall()  # an overflow would raise here
    if shape == "a{i} (b{i} OR c{i} OR d{i} -(":
        assert refused, "the deepest-costing shape must meet the refusal inside the typed bound (the test proves nothing else)"


def test_a_query_sqlite_cannot_read_is_a_named_422_not_a_500(client):
    """The query a reader found (17 levels of "a (w OR"): it parses, but its MATCH overflowed FTS5's parser stack."""
    q = "".join(f"a{i} (w{i} OR " for i in range(17)) + "apple" + ")" * 17
    got = client.get("/api/articles", params={"query": q})
    assert got.status_code == 422, got.text
    assert got.json()["detail"] == {"error": QUERY_TOO_DEEP, "code": fts.QUERY_LIMIT_CODE, "i18n": True}
    shallow = "".join(f"a{i} (w{i} OR " for i in range(3)) + "apple" + ")" * 3
    assert client.get("/api/articles", params={"query": shallow}).status_code == 200


def test_both_sentences_are_keys_in_every_language():
    for f in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        keys = json.loads(f.read_text(encoding="utf-8"))
        assert QUERY_TOO_LONG in keys and QUERY_TOO_DEEP in keys, f.name


def test_the_http_mapping():
    deep = search_query_http_error(QueryTooComplexError(QUERY_TOO_DEEP))
    assert deep.status_code == 422
    assert deep.detail == {"error": QUERY_TOO_DEEP, "code": fts.QUERY_LIMIT_CODE, "i18n": True}
    shape = search_query_http_error(fts.ExclusionShapeError(fts.EXCLUSIONS_IN_OR))
    assert shape.status_code == 400 and shape.detail["code"] == fts.EXCLUSION_SHAPE_CODE
    other = search_query_http_error(SearchQueryError("unbalanced parentheses: missing ')'"), "Invalid query: ")
    assert other.status_code == 400 and isinstance(other.detail, str) and other.detail.startswith("Invalid query: ")
    refuse_query_limits("apple")
    refuse_query_limits(None)
    with pytest.raises(Exception) as got:
        refuse_query_limits("x" * (QUERY_MAX_CHARS + 1))
    assert got.value.status_code == 422 and got.value.detail["error"] == QUERY_TOO_LONG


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
        s.add(Article(url="https://alpha.example/1", canonical_url="https://alpha.example/1", source_id=src.id,
                      title="apple", content="apple", hash="1".ljust(64, "0"), language="en"))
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


@pytest.mark.parametrize(
    ("query", "sentence"),
    [("(" * 500, QUERY_TOO_DEEP), (_nested(QUERY_MAX_DEPTH + 1), QUERY_TOO_DEEP), ("apple " * 400, QUERY_TOO_LONG)],
)
def test_the_list_refuses_by_name(client, query, sentence):
    got = client.get("/api/articles", params={"query": query})
    assert got.status_code == 422, got.text
    assert got.json()["detail"] == {"error": sentence, "code": fts.QUERY_LIMIT_CODE, "i18n": True}


def test_the_list_still_answers_at_the_bound(client):
    got = client.get("/api/articles", params={"query": _nested(QUERY_MAX_DEPTH)})
    assert got.status_code == 200, got.text
    assert [r["title"] for r in got.json()["results"]] == ["apple"]


def test_a_watch_past_a_bound_is_refused_when_saved(client):
    got = client.post("/api/watches", json={"name": "w", "query": "(" * 100 + "apple", "threshold": 3, "window_days": 7})
    assert got.status_code == 422, got.text
    assert got.json()["detail"] == {"error": QUERY_TOO_DEEP, "code": fts.QUERY_LIMIT_CODE, "i18n": True}
    ok = client.post("/api/watches", json={"name": "w", "query": "apple", "threshold": 3, "window_days": 7})
    assert ok.status_code == 200, ok.text
    bad = client.patch(f"/api/watches/{ok.json()['id']}", json={"query": _nested(QUERY_MAX_DEPTH + 1)})
    assert bad.status_code == 422 and bad.json()["detail"]["error"] == QUERY_TOO_DEEP, bad.text
    # A watch query was already held to the same length by its model; the two bounds are one number.
    from src.api.watches import WatchBody, WatchPatch

    for model in (WatchBody, WatchPatch):
        assert any(getattr(m, "max_length", None) == QUERY_MAX_CHARS for m in model.model_fields["query"].metadata)


def test_the_omnibar_says_not_searchable_and_never_retries_as_a_phrase(client):
    from src.api.search_omni import _fts_hits

    db = next(app.dependency_overrides[get_db]())
    try:
        assert _fts_hits(db, "(" * 150) == ([], "(" * 150, False)
    finally:
        db.close()
    got = client.get("/api/search/omni", params={"q": "(" * 150})
    assert got.status_code == 200, got.text


def test_the_dump_search_names_the_reason(tmp_path):
    path = tmp_path / "dump_index.db"
    dump_index._open(path).close()
    out = dump_index.search("(" * 100 + "foo", index_file=path)
    assert out["items"] == [] and out["reason"] == "query-too-complex" and out["detail"] == QUERY_TOO_DEEP, out
    js = (_ROOT / "src" / "static" / "app-map.js").read_text(encoding="utf-8")
    assert 'reason === "query-too-complex"' in js


def test_the_list_refuses_before_it_parses_the_query(client, monkeypatch):
    """The API layer's own check: the list refuses before field_only_where (the first parse) is reached."""
    def _must_not_parse(*_a, **_k):
        raise AssertionError("the query was parsed before the API layer refused it")

    monkeypatch.setattr(fts, "field_only_where", _must_not_parse)
    got = client.get("/api/articles", params={"query": "apple " * 400})
    assert got.status_code == 422 and got.json()["detail"]["error"] == QUERY_TOO_LONG, got.text


def test_the_claim_check_refuses_by_name(client):
    got = client.get("/api/claims/workspace", params={"claim": "glaciers melt", "query": _nested(QUERY_MAX_DEPTH + 1)})
    assert got.status_code == 422, got.text
    assert got.json()["detail"] == {"error": QUERY_TOO_DEEP, "code": fts.QUERY_LIMIT_CODE, "i18n": True}


def test_the_search_tab_shows_a_refusal_not_a_failure():
    """Driven under node: the real _isExclusionsOnly / _articleFailureMessage of app-analysis.js."""
    import shutil
    import subprocess

    from tests.js_source_helper import function_source

    if shutil.which("node") is None:
        pytest.skip("node not available")
    src = (_ROOT / "src" / "static" / "app-analysis.js").read_text(encoding="utf-8")
    fns = "\n".join(function_source(src, n) for n in ("_searchRetryAfterSeconds", "_isRateLimited", "_isExclusionsOnly", "_articleFailureMessage"))
    js = f"""
global.OOI18N = {{t: (s) => "T:" + s, tf: (s, v) => s}};
global.window = {{OOI18N: global.OOI18N}};
{fns}
const e = new Error("stale words");
e.status = 422;
e.detail = {{error: {json.dumps(QUERY_TOO_DEEP)}, code: "query_too_complex", i18n: true}};
console.log(JSON.stringify({{refusal: _isExclusionsOnly(e), msg: _articleFailureMessage(e)}}));
"""
    r = subprocess.run(["node", node_file(js)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout.strip())
    assert out == {"refusal": True, "msg": "T:" + QUERY_TOO_DEEP}, out


_UNREADABLE = "".join(f"a{i} (w{i} OR " for i in range(17)) + "apple" + ")" * 17  # inside the typed bounds; FTS5 overflows


def test_a_watch_sqlite_cannot_read_is_refused_when_saved(client):
    got = client.post("/api/watches", json={"name": "w", "query": _UNREADABLE, "threshold": 3, "window_days": 7})
    assert got.status_code == 422, got.text
    assert got.json()["detail"] == {"error": QUERY_TOO_DEEP, "code": fts.QUERY_LIMIT_CODE, "i18n": True}


def test_an_older_watch_sqlite_cannot_read_is_marked_on_its_row(client):
    from src.database.models import Watch

    db = next(app.dependency_overrides[get_db]())
    try:
        db.add(Watch(name="old", query=_UNREADABLE, threshold=3, window_days=7, enabled=True))
        db.commit()
    finally:
        db.close()
    rows = client.get("/api/watches").json()
    rows = rows.get("watches", rows) if isinstance(rows, dict) else rows
    assert [r.get("query_refused") for r in rows if r["name"] == "old"] == [QUERY_TOO_DEEP]


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(
            lambda c, q: c.get("/api/framing", params={"query": q}),
            # the framing router needs the [analysis] extra: on a core-only install the route is not mounted (404)
            marks=pytest.mark.skipif(
                importlib.util.find_spec("vaderSentiment") is None, reason="framing needs the [analysis] extra"
            ),
            id="framing",
        ),
        lambda c, q: c.post("/api/reports/evidence", json={"query": q}),
        lambda c, q: c.post("/api/reports/methods", json={"query": q}),
        lambda c, q: c.post("/api/claims/trail-bundle", json={"claim": "glaciers melt", "query": q}),
        lambda c, q: c.get("/api/articles/export", params={"query": q, "format": "csv"}),
    ],
    ids=["framing", "evidence", "methods", "trail-bundle", "export"],
)
def test_every_search_route_refuses_by_name(client, call):
    got = call(client, _nested(QUERY_MAX_DEPTH + 1))
    assert got.status_code == 422, got.text
    assert got.json()["detail"] == {"error": QUERY_TOO_DEEP, "code": fts.QUERY_LIMIT_CODE, "i18n": True}


def _andor(n: int, leaf: str) -> str:
    return "".join(f"a{i} (w{i} OR " for i in range(n)) + leaf + ")" * n


def test_a_watch_is_checked_with_the_index_forms_a_pass_renders(client):
    """An Arabic prefix renders with its folded form in one more bracket; the save check renders it as the pass does."""
    q = _andor(16, "مدرسة*")
    with pytest.raises(QueryTooComplexError):
        fts.check_search_readable(q)
    got = client.post("/api/watches", json={"name": "w", "query": q, "threshold": 3, "window_days": 7})
    assert got.status_code == 422 and got.json()["detail"]["error"] == QUERY_TOO_DEEP, got.text


def test_an_exclusions_only_watch_is_checked_too(client):
    """Its MATCH is the excluded part, which a pass also renders; a saved search may hold one beside filters."""
    q = "-(" + _andor(17, "apple") + ")"
    got = client.post("/api/watches", json={"name": "w", "query": q, "threshold": 0, "window_days": 7,
                                            "filters": {"language": ["en"]}})
    assert got.status_code == 422 and got.json()["detail"]["error"] == QUERY_TOO_DEEP, got.text


def test_a_watch_the_pass_can_read_is_not_refused(client):
    """No false refusal: with no cross-language ring for its words, the pass renders 16 levels of this shape fine."""
    q = _andor(16, "apple")
    fts.check_search_readable(q)  # the pass's own render reads
    got = client.post("/api/watches", json={"name": "w", "query": q, "threshold": 3, "window_days": 7})
    assert got.status_code == 200, got.text


def test_a_filters_only_edit_is_checked_with_the_query_it_keeps(client, monkeypatch):
    """Dropping "exact" turns the ring back on, so the same query can render deeper; the edit is checked as a save."""
    from src.analytics import watches as w_mod

    q = _andor(16, "apple")
    ok = client.post("/api/watches", json={"name": "w", "query": q, "threshold": 3, "window_days": 7, "filters": {"exact": True}})
    assert ok.status_code == 200, ok.text
    monkeypatch.setattr(w_mod, "watch_concept", lambda session, query: (lambda term: [term + "s"]))  # every word ringed
    bad = client.patch(f"/api/watches/{ok.json()['id']}", json={"filters": {}})
    assert bad.status_code == 422 and bad.json()["detail"]["error"] == QUERY_TOO_DEEP, bad.text
