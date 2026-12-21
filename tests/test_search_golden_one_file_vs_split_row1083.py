"""Row 1083 (R1040): a search over the shared file and its segments answers what the same corpus in one file answers.

The same articles, with the same ids, the same sources and the same keyword mentions, are built twice: once split over the
shared file and two segment files, once in the shared file alone (the path every store takes today). A battery of queries
runs through the endpoint's own query function on both, and the two must agree on:

- the total, the exact count and the set of matches, for every query, filter and page;
- the order, for every sort other than relevance, in both directions, on every page;
- for relevance: the order whenever every match lies in one file (bm25 then reads one file's statistics on both paths).
  Across files bm25 is computed inside each file (its own document count and average length), so the split order can
  differ from the one-file order while the set is the same (the R1045 sentence the list then carries says so): the test
  measures that gap and keeps it inside a stated bound, so a change that makes it worse is seen.
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from src.database import at_rest_state, segment_open, segment_write
from tests._app_engine import app_sqlite_engine

_VOCAB = ["harbour", "port", "crane", "pilot", "fee", "rail", "freight", "strike", "tariff", "grain", "wheat", "steel", "ship", "dock", "quay", "canal", "river", "storm", "budget", "minister", "election", "vote", "court", "ruling", "climate", "flood", "drought", "heat", "record", "market", "price", "index"]
_LEXICON = _VOCAB + [f"w{i}" for i in range(600)]
_WEIGHTS = [1 / (r + 8) for r in range(len(_LEXICON))]
_LANGS = ("en", "en", "fr", "de", None)
_SOURCES = ((7, "Seven", "seven.test", "ports"), (8, "eight", "eight.test", "rail"), (9, "ALPHA", "a.test", "ports,rail"),
            (10, "Éclair", "e.test", ""))
_PER_FILE = 40


@pytest.fixture(autouse=True)
def _closed_after():
    yield
    segment_open.close_all()


def _store(d: Path, monkeypatch) -> sqlite3.Connection:
    d.mkdir()
    (d / at_rest_state.RECORD_NAME).write_text(json.dumps({"version": 1, "stores": {}}), encoding="utf-8")
    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    monkeypatch.setattr(segment_open, "SEGMENT_WRITES_ENABLED", True)
    monkeypatch.setattr(segment_open, "_shared_is_encrypted", lambda: False)
    from src.database.fts import ensure_fts
    from src.database.models import Base

    eng = app_sqlite_engine(d / "open_omniscience.db")
    Base.metadata.create_all(eng)
    ensure_fts(eng)
    eng.dispose()
    con = sqlite3.connect(d / "open_omniscience.db", isolation_level=None, check_same_thread=False)
    con.executemany("INSERT INTO sources (id, name, domain, tags) VALUES (?, ?, ?, ?)", _SOURCES)
    con.executemany(
        "INSERT INTO keywords (id, term, normalized_term, mention_count, article_count) VALUES (?, ?, ?, 0, 0)",
        [(3, "harbour", "harbour"), (4, "rail", "rail")],
    )
    return con


def _words(rng: random.Random, k: int) -> str:
    """``k`` words drawn as a language draws them: the named terms first, then a long tail, Zipf-weighted."""
    return " ".join(rng.choices(_LEXICON, weights=_WEIGHTS, k=k))


def _articles(rng: random.Random, n: int) -> list[dict]:
    out = []
    for _ in range(n):
        body = _words(rng, rng.randint(15, 220))
        title = rng.choice([None, "", _words(rng, rng.randint(1, 6)).capitalize()])
        u = f"https://g.test/{rng.getrandbits(48):012x}"
        out.append({
            "url": u, "canonical_url": u, "source_id": rng.choice(_SOURCES)[0], "title": title, "content": body,
            "hash": f"{rng.getrandbits(64):016x}", "language": rng.choice(_LANGS),
            "word_count": rng.choice([None, 0, 5, 5, 100, rng.randint(1, 900)]),
            "published_at": rng.choice([None, datetime(2024, 1, 1), datetime(2025, 6, 1) + timedelta(days=rng.randint(0, 90))]),
        })
    return out


def _mentions(rng: random.Random, aid: int, a: dict) -> list[dict]:
    rows = []
    for kid, term in ((3, "harbour"), (4, "rail")):
        n = a["content"].split().count(term)
        if n:
            rows.append({"keyword_id": kid, "article_id": aid, "source_id": a["source_id"], "count": n})
    return rows


def _insert_shared(con: sqlite3.Connection, items: list[tuple[int | None, dict]]) -> list[int]:
    """Rows into the shared file through the app's own model (so its FTS triggers run), with the given ids."""
    from sqlalchemy.orm import Session

    from src.database.models import Article, KeywordMention

    eng = app_sqlite_engine(Path(con.execute("PRAGMA database_list").fetchone()[2]))
    ids = []
    with Session(eng) as s:
        for aid, a in items:
            row = Article(**({"id": aid} if aid is not None else {}), **a)
            s.add(row)
            s.flush()
            for m in _mentions(None, row.id, a):  # type: ignore[arg-type]
                s.add(KeywordMention(**m))
            ids.append(row.id)
        s.commit()
    eng.dispose()
    return ids


def _open(d: Path):
    path = d / "open_omniscience.db"
    sset = segment_open.start_background_open(lambda: sqlite3.connect(path, check_same_thread=False))
    assert sset is not None
    assert sset._done.wait(30)
    return sset


def _build(tmp_path: Path, monkeypatch, seed: int) -> tuple[Path, Path, dict[int, int]]:
    """The same corpus split (shared + 2 segments) and whole (one file). Returns both folders and each id's file in the split."""
    rng = random.Random(seed)
    batches = [_articles(rng, _PER_FILE) for _ in range(3)]
    split = tmp_path / "split"
    con = _store(split, monkeypatch)
    where: dict[int, int] = {}
    everything: list[tuple[int, dict]] = []
    for aid in _insert_shared(con, [(None, a) for a in batches[0]]):
        where[aid] = 0
    everything += list(zip(sorted(where), batches[0], strict=True))
    w = segment_write.open_writer(con)
    for n, batch in enumerate(batches[1:], start=1):
        if n > 1:
            w = segment_write.rollover(w)
        with w.transaction() as t:
            ids = t.add_articles(batch)
            t.add_rows("keyword_mentions", [m for aid, a in zip(ids, batch, strict=True) for m in _mentions(rng, aid, a)])
        for aid, a in zip(ids, batch, strict=True):
            where[aid] = n
            everything.append((aid, a))
    w.close()
    con.close()
    segment_open.close_all()

    whole = tmp_path / "whole"
    con = _store(whole, monkeypatch)
    _insert_shared(con, everything)
    con.close()
    return split, whole, where


def _run(d: Path, monkeypatch, cases: list[dict], *, with_segments: bool) -> list[tuple]:
    from sqlalchemy.orm import Session

    from src.api.main import _query_articles

    monkeypatch.setenv("OO_DATA_DIR", str(d))
    import src.api.unlock as unlock

    monkeypatch.setattr(unlock, "main_db_path", lambda **_: d / "open_omniscience.db")
    segment_open.close_all()
    if with_segments:
        _open(d)
    eng = app_sqlite_engine(d / "open_omniscience.db")
    out = []
    try:
        with Session(eng) as s:
            for c in cases:
                kw = dict(c)
                cov: dict = {}
                rows, total = _query_articles(
                    s, query=kw.pop("query"), source=kw.pop("source", None), start_date=None, end_date=None,
                    language=kw.pop("language", None), tags=kw.pop("tags", None), offset=kw.pop("offset", 0),
                    limit=kw.pop("limit", None), coverage=cov, **kw,
                )
                _none, exact = _query_articles(
                    s, query=c["query"], source=c.get("source"), start_date=None, end_date=None,
                    language=c.get("language"), tags=c.get("tags"), offset=0, limit=1, count_all=True,
                    **{k: v for k, v in c.items() if k in ("keyword_id",)},
                )
                if with_segments:
                    assert cov.get("searched") == cov.get("total") == 2, (c, cov)
                out.append(([r.id for r in rows], total, exact))
    finally:
        eng.dispose()
        segment_open.close_all()
    return out


_QUERIES = ["harbour", "rail", "harbour rail", '"grain wheat"', "harbour OR rail", "harbour NOT rail", "har*", "price index",
            "storm", "source:eight harbour", "tag:ports grain", "nothingmatchesthis"]
_SORTS = [("title", "asc"), ("title", "desc"), ("source", "asc"), ("source", "desc"), ("language", "asc"),
          ("language", "desc"), ("words", "asc"), ("words", "desc"), ("date", "asc"), ("date", "desc")]


def _cases() -> list[dict]:
    cases: list[dict] = []
    for q in _QUERIES:
        cases.append({"query": q})
        for by, direction in _SORTS:
            cases.append({"query": q, "sort_by": by, "sort_dir": direction})
            cases.append({"query": q, "sort_by": by, "sort_dir": direction, "limit": 7, "offset": 7})
        cases.append({"query": q, "language": "fr"})
        cases.append({"query": q, "source": "Seven", "sort_by": "date", "sort_dir": "desc"})
    cases.append({"query": "harbour", "sort_by": "keyword_count", "sort_dir": "desc", "keyword_id": 3})
    cases.append({"query": "rail", "sort_by": "keyword_count", "sort_dir": "asc", "keyword_id": 4})
    return cases


@pytest.mark.parametrize("seed", [1083, 409])
def test_the_split_search_answers_what_the_one_file_search_answers(tmp_path, monkeypatch, seed):
    split, whole, where = _build(tmp_path, monkeypatch, seed)
    assert sorted(set(where.values())) == [0, 1, 2]
    cases = _cases()
    got = _run(split, monkeypatch, cases, with_segments=True)
    want = _run(whole, monkeypatch, cases, with_segments=False)
    overlaps: list[float] = []
    matched = 0
    for c, (g_ids, g_total, g_exact), (w_ids, w_total, w_exact) in zip(cases, got, want, strict=True):
        assert g_total == w_total, ("total", c)
        assert g_exact == w_exact == w_total, ("exact count", c)
        if w_total:
            matched += 1
        ranked = "sort_by" not in c
        if not ranked:
            assert g_ids == w_ids, ("order", c)
            continue
        assert set(g_ids) == set(w_ids), ("matches", c)
        if len({where[i] for i in w_ids}) <= 1:
            assert g_ids == w_ids, ("relevance within one file", c)
        elif len(w_ids) >= 10:
            overlaps.append(len(set(g_ids[:10]) & set(w_ids[:10])) / 10)
    assert matched >= len(cases) - 30, "the battery matches something in nearly every case"
    assert len(overlaps) >= 8, "most ranked queries span several files"
    # R1044/R1045: the relevance order across files can differ from the one-file order (same set). Measured on this battery (2026-12-16, 40 articles a file,
    # seeds 1083 and 409): the best ten across files hold 89 % of the one-file best ten on average, 40 % at worst (a rare
    # two-term query, whose two terms' weights each file computes from its own counts). The floors sit just below, so a
    # change that makes the order much worse fails here. Global statistics (row 1089) would make it exact.
    assert sum(overlaps) / len(overlaps) >= 0.80, overlaps
    assert min(overlaps) >= 0.30, overlaps


# --- R1044/R1045: the "ranked separately" statement travels with every relevance list merged across files -----------------------

_PARTS = "Ranked separately in each part of your library, so the order can differ from a single-file search; the set of results is the same."


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from src.api.main import app, get_db, limiter
    from src.config import kv_store
    from src.database.country_form import stamp_new_store
    from src.database.fts import ensure_fts
    from src.database.models import Base

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 's.db'}")
    kv_store.kv_invalidate()
    engine = app_sqlite_engine(tmp_path / "s.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    stamp_new_store(engine, had_tables=False)
    ensure_fts(engine)
    TS = sessionmaker(bind=engine, future=True)

    def _db():
        db = TS()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _db
    limiter.reset()
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
    limiter.reset()
    kv_store.kv_invalidate()
    engine.dispose()


def _fake_search(monkeypatch, coverage: dict) -> None:
    import src.api.main as main_mod

    def fake(db, **kw):
        if kw.get("coverage") is not None:
            kw["coverage"].update(coverage)
        if coverage.get("capped") and kw.get("capped") is not None:
            # as _query_articles does (main.py, R864 (4)): a capped segment search also fills the caller's capped dict,
            # which sends an export through its second result_ordering call
            kw["capped"]["cap"] = int(coverage.get("cap") or 20000)
        return [], 0

    monkeypatch.setattr(main_mod, "_query_articles", fake)


_TWO_FILES = {"searched": 2, "total": 2, "capped": False, "cap": 20000, "not_covered": 0}
_CAPPED = "Ranked separately in each part of your library, and only the best matches of each part were kept, so the order and which articles are shown and counted can differ from a single-file search."


@pytest.mark.parametrize(("coverage", "params", "said"), [
    (_TWO_FILES, {"query": "harbour"}, True),
    (_TWO_FILES, {"query": "harbour", "sort_by": "date"}, False),  # every other order is exact across files
    ({}, {"query": "harbour"}, False),  # one file: bm25 reads one file's counts
    ({"searched": 0, "total": 2, "capped": False, "cap": 20000, "not_covered": 2}, {"query": "harbour"}, False),
])
def test_the_list_says_the_order_can_differ_only_when_relevance_spans_files(client, monkeypatch, coverage, params, said):
    _fake_search(monkeypatch, coverage)
    d = client.get("/api/articles", params=params).json()
    assert (d["ordering"].get("parts_statement") == _PARTS) is said, d["ordering"]


@pytest.mark.parametrize(("extra", "params", "want"), [
    ({"capped": True}, {"query": "harbour"}, _CAPPED),  # row 1123: each file kept its own best: the set can differ too
    ({"capped": True, "relevance_exact": True}, {"query": "harbour"}, None),  # row 1089 proved the rows asked for: as before
    ({"capped": True}, {"query": "harbour", "sort_by": "date"}, None),
    ({"capped": False}, {"query": "harbour"}, _PARTS),  # below the cap every match of every file is in: the set is the same
])
def test_above_the_cap_across_files_the_list_says_the_set_can_differ_too(client, monkeypatch, extra, params, want):
    _fake_search(monkeypatch, {**_TWO_FILES, **extra})
    d = client.get("/api/articles", params=params).json()
    assert d["ordering"].get("parts_statement") == want, d["ordering"]


@pytest.mark.parametrize("fmt", ["csv", "json"])
@pytest.mark.parametrize(("extra", "params", "want"), [
    ({"capped": True}, {"query": "harbour"}, _CAPPED),
    ({"capped": True, "relevance_exact": True}, {"query": "harbour"}, None),
    ({"capped": True}, {"query": "harbour", "sort_by": "date"}, None),
])
def test_an_export_above_the_cap_across_files_carries_the_capped_statement(client, monkeypatch, fmt, extra, params, want):
    _fake_search(monkeypatch, {**_TWO_FILES, **extra})
    r = client.get("/api/articles/export", params={**params, "format": fmt})
    assert r.status_code == 200, r.text
    if fmt == "csv":
        assert r.headers.get("X-OO-Ordering-Parts") == want
        assert r.headers.get("X-OO-Candidate-Cap") == "20000"
    else:
        assert r.json()["ordering"].get("parts_statement") == want
        assert r.json().get("candidate_cap") == 20000


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_an_export_of_a_relevance_list_across_files_carries_the_statement(client, monkeypatch, fmt):
    _fake_search(monkeypatch, _TWO_FILES)
    r = client.get("/api/articles/export", params={"query": "harbour", "format": fmt})
    assert r.status_code == 200, r.text
    if fmt == "csv":
        assert r.headers.get("X-OO-Ordering-Parts") == _PARTS
    else:
        assert r.json()["ordering"]["parts_statement"] == _PARTS
    _fake_search(monkeypatch, {})
    r = client.get("/api/articles/export", params={"query": "harbour", "format": fmt})
    assert "X-OO-Ordering-Parts" not in r.headers
    if fmt == "json":
        assert "parts_statement" not in r.json()["ordering"]


def test_both_interfaces_show_the_statement_and_every_language_has_it():
    import glob

    from tests.js_source_helper import read_static

    full = read_static("app-analysis.js")
    assert "ordering.parts_statement" in full and "_anSegmentsNote(d.segments, t, TFW, d.ordering)" in full
    simple = (Path(__file__).resolve().parents[1] / "src" / "static" / "simple" / "simple.js").read_text(encoding="utf-8")
    assert "parts_statement" in simple and _PARTS in simple and _CAPPED in simple
    assert _CAPPED in full
    for pattern in ("src/static/locales/*.json", "src/static/simple/locales/*.json"):
        files = sorted(glob.glob(str(Path(__file__).resolve().parents[1] / pattern)))
        assert len(files) == 12, pattern
        for f in files:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
            strings = d.get("strings", d)
            assert strings.get(_PARTS), f
            assert strings.get(_CAPPED), f


def test_both_interfaces_show_the_capped_sentence_on_any_value_but_the_old_one():
    # the JS picks a sentence by comparing the payload with R1045's text: that text shows R1045's sentence, anything
    # else the capped one (a swapped branch would show "the set of results is the same" on a capped list)
    import re
    root = Path(__file__).resolve().parents[1] / "src" / "static"
    an = (root / "app-analysis.js").read_text(encoding="utf-8")
    simple = (root / "simple" / "simple.js").read_text(encoding="utf-8")
    q = lambda x: re.escape(json.dumps(x))  # noqa: E731
    assert re.search(r"const capped = across && ordering\.parts_statement !== " + q(_PARTS) + r";\s*"
                     r"const method = !across \? \"\" : capped\s*\? t\(" + q(_CAPPED) + r"\)\s*: t\(" + q(_PARTS) + r"\)", an)
    assert re.search(r"parts_statement === " + q(_PARTS) + r"\s*\? t\(" + q(_PARTS) + r"\)\s*: t\(" + q(_CAPPED) + r"\)", simple)
