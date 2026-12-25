"""An article set opened by its ids (row 1465): its list is paged and sorted like any other, its file holds the same articles in
the same order, and a set longer than what one read takes says so."""

from __future__ import annotations

import csv
import io
import json
import re
import subprocess
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api import insights
from src.api import main as m
from src.api.main import app
from src.database.models import Article, DerivedMeta, Keyword, KeywordMention, Source
from src.database.segment_delete import INTENT_PREFIX
from src.database.session import session_scope

_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def made(client) -> list[int]:
    """Nine articles of two sources: titles run against the ids, two carry the same date, one has no word count, one is quarantined."""
    tag = uuid.uuid4().hex[:8]
    with session_scope() as s:
        srcs = [Source(name=f"{n} {tag}", domain=f"{n}-{tag}.example", source_type=kind) for n, kind in (("Zulu", "news"), ("Alpha", "cited"))]
        s.add_all(srcs)
        s.flush()
        rows = [
            Article(source_id=srcs[i % 2].id, title=f"{'IHGFEDCBA'[i]} harbour {tag}", content="harbour " * (i + 1), hash=f"{tag}{i}",
                    url=f"https://x-{tag}.example/{i}", canonical_url=f"https://x-{tag}.example/{i}", language="en",
                    word_count=None if i == 3 else i + 1, published_at=datetime(2026, 1, 1 + i // 2), quarantined=i == 8)
            for i in range(9)
        ]
        s.add_all(rows)
        s.flush()
        return [r.id for r in rows]


def _list(client, ids, **params):
    r = client.get("/api/articles", params={"ids": ",".join(map(str, ids)), **params})
    assert r.status_code == 200, r.text
    return r.json()


def _ids(payload) -> list[int]:
    return [r["id"] for r in payload["results"]]


def test_each_page_is_the_next_part_of_the_set_in_the_order_given(client, made):
    asked = [made[i] for i in (5, 2, 7, 8, 0, 2, 1)]  # 8 is quarantined, 2 is named twice
    want = [made[i] for i in (5, 2, 7, 0, 1)]
    pages = [_list(client, asked, limit=2, offset=o) for o in (0, 2, 4, 6)]
    assert [_ids(p) for p in pages] == [want[:2], want[2:4], want[4:], []]
    assert {p["total"] for p in pages} == {5} and [p["offset"] for p in pages] == [0, 2, 4, 6]
    assert all(p["total_exact"] is True and "ids_left_out" not in p and p["ordering"]["by"] == "request" for p in pages)


@pytest.mark.parametrize("sort, order", [
    (("title", "asc"), [7, 6, 5, 4, 3, 2, 1, 0]), (("title", "desc"), [0, 1, 2, 3, 4, 5, 6, 7]),
    (("date", "desc"), [7, 6, 5, 4, 3, 2, 1, 0]), (("date", "asc"), [1, 0, 3, 2, 5, 4, 7, 6]),  # a tie: newest id first
    (("words", "asc"), [3, 0, 1, 2, 4, 5, 6, 7]),  # no count sorts lowest
    (("source", "asc"), [7, 5, 3, 1, 6, 4, 2, 0]),
])
def test_a_sort_orders_the_whole_set_and_says_so_and_the_file_agrees(client, made, sort, order):
    params = {"sort_by": sort[0], "sort_dir": sort[1]}
    want = [made[i] for i in order]
    got = _ids(_list(client, made, limit=3, **params)) + _ids(_list(client, made, limit=30, offset=3, **params))
    assert got == want
    said = _list(client, made, **params)["ordering"]
    assert (said["by"], said["direction"]) == sort
    r = client.get("/api/articles/export", params={"ids": ",".join(map(str, made)), "format": "csv", **params})
    assert [int(row[0]) for row in list(csv.reader(io.StringIO(r.text)))[1:]] == want


def test_the_channel_choice_narrows_the_set_and_its_total(client, made):
    d = _list(client, made, source_type="cited", limit=2)
    assert d["total"] == 4 and _ids(d) == [made[1], made[3]]


def _exported(client, ids, **params) -> list[int]:
    r = client.get("/api/articles/export", params={"ids": ",".join(map(str, ids)), "format": "json", **params})
    assert r.status_code == 200, r.text
    d = r.json()
    return [x["id"] for x in (d["articles"] if isinstance(d, dict) else d)]


def test_the_file_takes_the_channel_and_the_set_aside_choice_too(client, made):
    for params in ({"source_type": "cited"}, {"include_quarantined": "true"}, {}):
        assert _exported(client, made, **params) == _ids(_list(client, made, limit=50, **params)), params
    assert made[8] in _exported(client, made, include_quarantined="true") and made[8] not in _exported(client, made)


def test_a_source_being_deleted_is_in_neither_the_list_nor_the_file(client, made):
    with session_scope() as s:
        sid = s.get(Article, made[0]).source_id
        s.add(DerivedMeta(key=INTENT_PREFIX + str(sid), value=json.dumps({"v": 2, "source": sid, "segments": [], "shifts": {}})))
    # The gate is cached per data version, which starts again when an earlier test's app shut down in this process.
    insights._read_cache.clear()
    try:
        want = [made[i] for i in (1, 3, 5, 7)]
        assert _ids(_list(client, made)) == want and _exported(client, made) == want
    finally:
        with session_scope() as s:
            s.query(DerivedMeta).filter(DerivedMeta.key == INTENT_PREFIX + str(sid)).delete()
        insights._read_cache.clear()
    assert len(_ids(_list(client, made))) == 8


def test_a_sort_by_a_words_count_orders_the_set(client, made):
    with session_scope() as s:
        kw = Keyword(term=f"kw{made[0]}", normalized_term=f"kw{made[0]}", language="en")
        s.add(kw)
        s.flush()
        s.add_all([KeywordMention(keyword_id=kw.id, article_id=made[i], count=n) for i, n in ((2, 9), (5, 4), (0, 7))])
    params = {"sort_by": "keyword_count", "sort_dir": "desc", "query": f"kw{made[0]}"}
    assert _ids(_list(client, made, **params))[:3] == [made[2], made[0], made[5]] == _exported(client, made, **params)[:3]


def test_a_set_past_the_bound_says_how_many_were_left_out(client, made, monkeypatch):
    monkeypatch.setattr(m, "_ID_SET_MAX", 3)
    d = _list(client, [*made[:5], made[0]])
    assert _ids(d) == made[:3] and d["total"] == 3
    assert d["total_exact"] is False and d["ids_left_out"] == 2


def test_with_library_parts_the_total_is_a_lower_bound(client, made, monkeypatch):
    from src.analytics import corpus_files as cf

    monkeypatch.setattr(cf, "read_missed_segments", lambda before: True)
    assert _list(client, made)["total_exact"] is False


def test_the_page_keeps_as_many_ids_as_the_list_reads_and_says_when_it_kept_fewer():
    js = (_ROOT / "src/static/app-analysis.js").read_text(encoding="utf-8")
    assert int(re.search(r"const _AN_IDS_MAX = (\d+);", js).group(1)) == m._ID_SET_MAX
    proc = subprocess.run(["node", str(_ROOT / "tests" / "article_id_set_node_test.js")], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and "article_id_set_node_test.js: OK" in proc.stdout, proc.stdout + proc.stderr
