"""Row 1469 (whole-app audit, A8b-1): the local reader never translates the stored article's own text.

The page's translator looks every text node up among the interface's words. The reader wraps each keyword in a link, which makes
it a text node of its own, so in German "confirmed" was shown as "bestätigt" in the middle of an English article: a quotation the
outlet never printed. The same held for a title, a source or an author equal to an interface word.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests._app_engine import app_sqlite_engine
from tests.test_topbar_layout_row1038 import _playwright_reachable

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "static"
BODY = "The ministry said it was confirmed today.\nConfirmed\nconfirmed"
WORDS = {loc: json.loads((STATIC / "locales" / f"{loc}.json").read_text(encoding="utf-8")) for loc in ("de", "fr")}


@pytest.fixture
def page(tmp_path):
    """The real reader page of an article whose title, source, author and keywords all equal interface words."""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from src.api.main import app
    from src.database.models import Article, ArticleLink, Base, Source
    from src.database.session import get_db

    engine = app_sqlite_engine(tmp_path / "rd.db", future=True, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Sess = sessionmaker(bind=engine, future=True)

    def make(title="Search", content=BODY) -> str:
        with Sess() as s:
            if s.get(Source, 1) is None:
                s.add(Source(name="Sources", domain="wire.test", tags="news"))
                s.commit()
            url = f"https://wire.test/{title}-{len(content)}"
            a = Article(url=url, canonical_url=url, source_id=1, title=title, author="Settings", content=content, hash=url,
                        language="en", created_at=datetime.now(UTC))
            s.add(a)
            s.commit()
            aid = a.id
            link = "https://other.test/x"
            s.add(ArticleLink(article_id=aid, url=link, normalized_url=link, link_text="Read more", link_type="external", position=0))
            s.commit()

        def _db():
            d = Sess()
            try:
                yield d
            finally:
                d.close()

        app.dependency_overrides[get_db] = _db
        try:
            return TestClient(app).get(f"/api/articles/{aid}/view").text
        finally:
            app.dependency_overrides.pop(get_db, None)

    yield make
    engine.dispose()


def test_the_words_used_here_are_interface_words():
    """Otherwise the tests below would pass on an unfixed page."""
    for loc, words in WORDS.items():
        for w in ("confirmed", "Search", "Sources", "Settings", "Read more"):
            assert words[w] != w or (loc, w) == ("fr", "Sources"), (loc, w)


@pytest.mark.skipif(not _playwright_reachable(), reason="node or its playwright package is not reachable here")
def test_the_stored_text_stays_as_stored_while_the_interface_is_translated(page, tmp_path):
    html = tmp_path / "view.html"
    html.write_text(page(), encoding="utf-8")
    proc = subprocess.run(["node", str(ROOT / "tests" / "reader_stored_text_row1469_node_test.js"), str(html), str(STATIC)],
                          capture_output=True, text=True, encoding="utf-8", timeout=120, check=False)
    if proc.returncode == 3 and "Executable doesn't exist" in proc.stderr:
        pytest.skip("no Chromium build for playwright here")
    assert proc.returncode == 0, proc.stderr
    seen = json.loads(proc.stdout)
    assert seen["errors"] == []
    for loc in ("de", "fr"):
        got, words = seen[loc], WORDS[loc]
        assert got["h1"] == "Search", loc
        assert got["body"] == BODY.replace("\n", ""), loc
        assert got["marks"] == ["ministry", "confirmed", "Confirmed", "confirmed"], loc
        assert "Settings" in got["meta"] and "Sources" in got["meta"], loc
        assert got["cited"] == ["Read more"], loc
        assert words["Name"] + "Sources" in got["profile"], loc
        assert words["Author"] in got["meta"] and got["tab"] == words["Keywords"], "the interface itself is still translated"
        assert got["hover"] == words["Analyse this keyword across your corpus ↗"], loc


def test_the_page_marks_the_stored_text_and_leaves_its_own_words_translatable(page):
    html = page()
    assert "<h1 data-i18n-dyn>Search</h1>" in html and "<article data-i18n-dyn>" in html
    assert "<span data-i18n-dyn>Sources</span>" in html and "<span data-i18n-dyn>Settings</span>" in html
    bare = page(title="", content="")
    assert "<h1>(untitled)</h1>" in bare and "<article><p class='muted'>(no stored body)</p></article>" in bare


def test_the_names_found_in_the_text_and_the_source_tags_are_marked_too(page, monkeypatch):
    from types import SimpleNamespace

    from src.ai_layer import store as ai_store
    from src.timemap import datestore, whostore

    monkeypatch.setattr(whostore, "places_for_article", lambda *_a, **_k: [{"name": "Places", "country": "fr"}])
    monkeypatch.setattr(whostore, "entities_for_article", lambda *_a, **_k: {
        "people": [{"name": "People", "mentions": 2}], "organizations": [{"name": "Feed", "mentions": 1}]})
    monkeypatch.setattr(ai_store, "keywords_for_article", lambda *_a, **_k: [SimpleNamespace(kind="topic", term="Law")])
    monkeypatch.setattr(datestore, "for_article", lambda *_a, **_k: [
        {"id": 1, "date": "1945-05-08", "precision": "day", "status": "candidate", "snippet": "World"}])
    html = page()
    for word in ("Places", "People", "Feed", "Law", "news"):
        assert f"<span data-i18n-dyn>{word}</span>" in html, word
    assert re.search(r"data-i18n-dyn>“…World…”</div>", html)
    source = (ROOT / "src" / "api" / "main.py").read_text(encoding="utf-8")
    assert "_stored(_rel_titles[rid])" in source and "_stored(titles[m])" in source


def test_every_stored_text_the_script_draws_is_marked():
    js = (STATIC / "reader.js").read_text(encoding="utf-8")
    for drawn in ("esc(an.result)", "esc(an.prompt_text)", "esc(originalText())", "esc(k.evidence)", "esc(k.term)", "esc(t)", "esc(n.label)", "esc(center.label)"):
        for m in re.finditer(re.escape(drawn), js):
            assert "data-i18n-dyn" in js[max(0, m.start() - 230):m.start()], drawn
