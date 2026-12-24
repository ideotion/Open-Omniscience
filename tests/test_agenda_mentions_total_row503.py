"""Row 503: the Agenda date-mentions dialog states how many mentions there are, not how many it lists.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

GET /api/article-dates/by-date returned ``count = len(items)``, capped by ``limit`` (the dialog asks for 200), and
the dialog printed that as "{n} mentions" beside "Showing the first 200 mentions." -- a cap read as a total. The
route now also returns ``total``, from one COUNT over the same join and filters, run only when the list is full.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from src.api.article_dates import _count_for_date
from src.timemap import datestore
from tests.js_source_helper import function_source, read_static
from tests.node_program import node_file
from tests.test_agenda_mentions import _session


@pytest.fixture()
def client(tmp_path):
    from src.api.main import app
    from src.database.session import get_db

    Sess = _session(tmp_path)

    def _db():
        d = Sess()
        try:
            yield d
        finally:
            d.close()

    app.dependency_overrides[get_db] = _db
    try:
        with TestClient(app) as c:
            yield c, Sess
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_total_is_the_whole_set_when_the_list_is_capped(client):
    c, _ = client
    capped = c.get("/api/article-dates/by-date", params={"date": "2025-03-14", "limit": 1}).json()
    assert capped["count"] == 1 and len(capped["articles"]) == 1
    assert capped["total"] == 2
    full = c.get("/api/article-dates/by-date", params={"date": "2025-03-14"}).json()
    assert full["count"] == full["total"] == 2


def test_total_follows_the_same_filters(client):
    c, Sess = client
    tid = c.get("/api/article-dates/by-date", params={"date": "2025-03-14"}).json()["articles"][0]["id"]
    c.post(f"/api/article-dates/{tid}/confirm")
    one = c.get("/api/article-dates/by-date", params={"date": "2025-03-14", "status": "confirmed", "limit": 1}).json()
    assert one["total"] == 1
    with Sess() as s:
        for kw in ({}, {"status": "candidate"}, {"status": "confirmed"}, {"precision": "day"}, {"precision": "month"}):
            listed = datestore.articles_for_date(s, date_str="2025-03-14", limit=1000, **kw)
            # The count is pinned to the list it totals: same join, same filters.
            assert _count_for_date(s, date_str="2025-03-14", precision=kw.get("precision"), status=kw.get("status")) == len(listed), kw
        assert _count_for_date(s, date_str="not a date", precision=None, status=None) == 0
        assert _count_for_date(s, date_str="1999-01-01", precision=None, status=None) == 0


def test_total_leaves_out_what_the_list_leaves_out(client):
    """Each filter is exercised by a row it must drop: a stand-in article, a rejected tag, a month-precision row."""
    from datetime import date as _d

    from src.database.models import Article, ArticleMentionedDate
    from src.database.stand_in import ARTICLE_REASON

    _, Sess = client
    with Sess() as s:
        ghost = Article(url="https://wire.test/g", canonical_url="https://wire.test/g", source_id=1, title="Ghost",
                        hash="hg", language="en", content="x", quarantined=1, quarantine_reason=ARTICLE_REASON)
        s.add(ghost)
        s.flush()
        on = _d(2025, 3, 14)
        s.add(ArticleMentionedDate(article_id=ghost.id, mentioned_on=on, precision="day", status="candidate"))
        s.add(ArticleMentionedDate(article_id=1, mentioned_on=on, precision="month", status="candidate"))
        s.query(ArticleMentionedDate).filter_by(article_id=2, mentioned_on=on, precision="day").update({"status": "rejected"})
        s.commit()
        seen = {}
        for kw in ({}, {"status": "candidate"}, {"status": "rejected"}, {"precision": "day"}, {"precision": "month"}):
            listed = datestore.articles_for_date(s, date_str="2025-03-14", limit=1000, **kw)
            assert all(r["article_id"] != ghost.id for r in listed), "a stand-in article is never listed"
            seen[str(kw)] = len(listed)
            assert _count_for_date(s, date_str="2025-03-14", precision=kw.get("precision"), status=kw.get("status")) == len(listed), kw
        # Each filter had something to drop, so a count that skipped one would differ from its list.
        assert seen["{}"] == 3 and seen[str({"status": "rejected"})] == 1 and seen[str({"precision": "month"})] == 1


_NODE = r"""
const store = {};
global.window = {}; global.$ = (id) => (store[id] = store[id] || { innerHTML: "" }); global.esc = (s) => String(s);
global._tfn = (s, v) => String(s).replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null) ? String(v[k]) : m);
SRC
const rows = (n) => Array.from({ length: n }, (_, i) => ({ id: i + 1, article_id: i + 1, title: "A" + i, status: "candidate", precision: "day" }));
const out = {};
const run = (k, r, total) => { _agMentions.rows = r; _agMentions.total = total; _agRenderMentions(); out[k] = store["ag-mentions-body"].innerHTML; };
run("capped", rows(200), 1234);
run("exact", rows(200), 200);
run("short", rows(3), 3);
run("old", rows(200), 0);
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_dialog_prints_the_total_and_says_when_it_lists_fewer():
    js = read_static("app-agenda.js")
    src = "\n".join(function_source(js, n) for n in ("_agStatusLabel", "_agMentionRow", "_agRenderMentions"))
    src += "\n" + function_source(read_static("app-markets.js"), "fmtNum")  # the app's own formatter, not a stand-in
    consts = (
        "const AG_MENTIONS_LIMIT = 200;\n"
        "const _agMentions = { date: '2025-03-14', rows: [], total: 0, prev: {}, changed: false, gen: 1, busy: new Set() };\n"
    )
    out = subprocess.run(["node", node_file(_NODE.replace("SRC", consts + src))], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True)
    got = json.loads(out.stdout.strip().splitlines()[-1])
    first = "Showing the first 200 mentions."
    assert "1\u202f234 mentions" in got["capped"], "the total is digit-grouped by fmtNum like every other count"
    assert first in got["capped"]
    assert "200 mentions" in got["exact"] and first not in got["exact"], "200 of 200 is the whole set"
    assert "3 mentions" in got["short"] and "Showing the first" not in got["short"]
    # An older server without ``total``: the old reading, the cap line kept.
    assert "200 mentions" in got["old"] and first in got["old"]
