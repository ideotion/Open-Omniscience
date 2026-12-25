"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1330 (invariant #7): the article reader's "view this revision" link opened wikipedia.org without asking, because the
readers' guard acted only on links with the ``ext`` class; and a bulletin opened from the app had no guard at all.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html import unescape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.main import app
from src.database.models import Article, Source
from src.database.session import init_db, session_scope
from tests.js_source_helper import function_source

_ROOT = Path(__file__).resolve().parent.parent
_QUESTION = "Open an EXTERNAL site on the public web?"


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_the_guard_asks_for_every_link_to_another_host():
    proc = subprocess.run(["node", str(_ROOT / "tests" / "ext_confirm_node_test.js")], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_every_outside_link_of_a_wikipedia_article_carries_the_class_too():
    init_db()
    with session_scope() as s:
        # An edition no other test inserts, and both rows removed below: the database is shared by the whole run.
        src = Source(name="Row 1330 wiki", domain="ksh.wikipedia.org")
        s.add(src)
        s.flush()
        url = "https://ksh.wikipedia.org/wiki/Row_1330"
        a = Article(url=url, canonical_url=url, source_id=src.id, title="Row 1330", content="Body of the page.",
                    hash="row1330" + "0" * 57, language="en", source_revision="123456789")
        s.add(a)
        s.flush()
        aid, sid = a.id, src.id
    try:
        with TestClient(app) as client:
            page = client.get(f"/api/articles/{aid}/view").text
    finally:
        with session_scope() as s:
            s.delete(s.get(Article, aid))
            s.flush()
            s.delete(s.get(Source, sid))
    outside = re.findall(r"<a [^>]*href=[\"']https?://[^>]*>", page)
    assert any("oldid=123456789" in x for x in outside), outside
    assert all(re.search(r"class=[\"']ext\b", x) for x in outside), outside


@pytest.mark.parametrize("lang", ["en", "fr", "ar", "pt-BR", "xx", "../../x"])
def test_a_bulletin_opened_in_the_app_asks_and_a_saved_one_carries_no_script(monkeypatch, lang):
    from src.api import bulletin as mod

    page = "<!doctype html><html><head><title>t</title></head><body><main><a href=\"https://e.example/\">a</a></main></body></html>"
    monkeypatch.setattr(mod, "_require_gate", lambda: None)
    monkeypatch.setattr("src.bulletin.store.read_edition", lambda name: {"period": {}})
    monkeypatch.setattr("src.bulletin.review.apply_selection", lambda e, **k: e)
    monkeypatch.setattr("src.bulletin.render.render", lambda e, fmt, tr=None: page)
    monkeypatch.setattr(mod, "_bundle_stem", lambda e, f: "x")
    with TestClient(app) as client:
        q = {"fmt": "html", "lang": lang}
        saved = client.get("/api/bulletin/editions/e.json/render", params=q)
        opened = client.get("/api/bulletin/editions/e.json/render", params={**q, "ask_links": "true"})
    assert saved.status_code == opened.status_code == 200, opened.text
    assert saved.text == page
    assert opened.text.count('<script src="/static/ext-confirm.js" defer></script></head>') == 1
    said, note = map(unescape, re.search(r'<body data-ext-question="([^"]*)" data-ext-note="([^"]+)">', opened.text).groups())
    code = lang.split("-")[0]
    f = _ROOT / "src" / "static" / "locales" / f"{code}.json"
    expected = json.loads(f.read_text(encoding="utf-8"))[_QUESTION] if code in ("fr", "ar", "pt") else _QUESTION
    assert said == expected
    assert note != said and (code in ("fr", "ar", "pt") or note.startswith("This leaves your local copy"))


def test_the_real_rendered_page_takes_the_guard():
    """The guard is put in by the page's own ``</head>`` and ``<body>``: a renderer that wrote them otherwise would lose it."""
    from src.api.bulletin import _ask_before_links
    from src.bulletin.render import render

    page = render({"period": {}}, "html")
    opened = _ask_before_links(page, "de")
    assert "ext-confirm.js" not in page and opened.count("/static/ext-confirm.js") == 1
    assert re.search(r'<body data-ext-question="[^"]+" data-ext-note="[^"]+"><main>', opened)


def test_the_language_code_never_leaves_the_locale_folder(monkeypatch):
    from src.api.bulletin import _ask_before_links

    read: list[str] = []
    real = Path.read_text

    def spy(self, *a, **k):
        if self.suffix == ".json":
            read.append(str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)
    for lang in ("../../../x", "/etc/passwd", "f/r", "fr"):
        assert "data-ext-question" in _ask_before_links("<head></head><body>", lang)
    assert [Path(p).name for p in read] == ["fr.json"], read


def test_a_sentence_with_a_quote_in_it_stays_inside_its_attribute(monkeypatch):
    from src.api.bulletin import _ask_before_links

    monkeypatch.setattr(json, "loads", lambda _s: {_QUESTION: '"><b>x'})
    assert 'data-ext-question="&quot;&gt;&lt;b&gt;x"' in _ask_before_links("<head></head><body>", "fr")


def test_a_link_with_no_preview_to_show_asks_too():
    src = (_ROOT / "src" / "static" / "app-home.js").read_text(encoding="utf-8")
    assert "if (!dlg) { _openAfterConfirm(url); return false; }" in function_source(src, "openLinkPreview")
    ask = function_source(src, "_openAfterConfirm")
    assert re.search(r"if \(confirm\(.*?\)\) window\.open\(url,", ask, re.S), ask
    assert ask.count("window.open(") == 1
