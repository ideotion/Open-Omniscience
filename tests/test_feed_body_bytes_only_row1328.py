"""Row 1328: the feed parser is always given an in-memory stream.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
import io
import uuid
from datetime import UTC, datetime
from pathlib import Path

import feedparser
import pytest

from src.database.models import Source
from src.database.session import SessionLocal, init_db
from src.ingest import FetchError, FetchResult

_ROOT = Path(__file__).resolve().parents[1]

_RSS = (
    '<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
    "<item><title>Zürich</title><link>https://example.org/a</link></item></channel></rss>"
)


@pytest.fixture
def given(monkeypatch) -> list:
    """What each call handed the parser; the real parser still answers."""
    seen: list = []
    real = feedparser.parse

    def _parse(source, *a, **k):
        seen.append(type(source))
        return real(source, *a, **k)

    monkeypatch.setattr(feedparser, "parse", _parse)
    return seen


class _Fetcher:
    def __init__(self):
        self.asked: list[str] = []

    def fetch(self, url, **kwargs):
        self.asked.append(url)
        if len(self.asked) > 1:
            raise FetchError("HTTP 404")  # an entry page: only that it was asked for matters here
        return FetchResult(
            requested_url=url,
            final_url=url,
            status_code=200,
            content=_RSS,
            content_type="application/rss+xml",
            fetched_at=datetime.now(UTC),
        )


def test_a_collection_pass_gives_the_parser_a_stream(given):
    from src.ingest.pipeline import ingest_source

    init_db()
    fetcher = _Fetcher()
    host = f"feed-{uuid.uuid4().hex[:10]}.example.org"
    with SessionLocal() as s:
        src = Source(name=host, domain=host, rss_url=f"https://{host}/feed.xml")
        s.add(src)
        s.commit()
        tally = ingest_source(s, src, fetcher=fetcher)
    assert given == [io.BytesIO]
    assert tally["entries"] == 1
    assert fetcher.asked[1:] == ["https://example.org/a"]


def test_the_scripts_give_the_parser_a_stream(given):
    from scripts.analysis.verify_candidate_feeds import parse_feed
    from scripts.stat_news_check import feed_entries

    for body in (_RSS, _RSS.encode("utf-8")):
        assert [(e["title"], e["link"]) for e in parse_feed(body)] == [("Zürich", "https://example.org/a")]
    assert feed_entries(_RSS) == 1
    assert given == [io.BytesIO] * 3


def _departures(tree: ast.AST) -> tuple[int, list[int]]:
    """``(calls in the one accepted form, lines in any other)``. Accepted: ``import feedparser`` and
    ``feedparser.parse(io.BytesIO(...))``; any other use of the module's parser or another spelling of it is a departure."""
    accepted: set[int] = set()
    bad: list[int] = []
    for n in ast.walk(tree):
        if (
            isinstance(n, ast.Call)
            and ast.unparse(n.func) == "feedparser.parse"
            and n.args
            and isinstance(n.args[0], ast.Call)
            and ast.unparse(n.args[0].func) == "io.BytesIO"
        ):
            accepted.add(id(n.func))
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            other = n.attr == "parse" and ast.unparse(n).split(".")[0] == "feedparser" and id(n) not in accepted
        elif isinstance(n, ast.ImportFrom):
            other = (n.module or "").split(".")[0] == "feedparser"
        elif isinstance(n, ast.Import):
            other = any(a.name.split(".")[0] == "feedparser" and (a.asname or a.name != "feedparser") for a in n.names)
        elif isinstance(n, ast.Call) and ast.unparse(n.func).split(".")[-1] in {"import_module", "__import__"}:
            other = any(isinstance(a, ast.Constant) and str(a.value).split(".")[0] == "feedparser" for a in n.args)
        else:
            other = False
        if other:
            bad.append(n.lineno)
    return len(accepted), bad


def test_every_call_to_the_feed_parser_is_given_an_in_memory_stream():
    calls: dict[str, int] = {}
    wrong: list[str] = []
    for top in ("src", "scripts"):
        for path in sorted((_ROOT / top).rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "feedparser" not in text:
                continue
            rel = path.relative_to(_ROOT).as_posix()
            good, bad = _departures(ast.parse(text))
            if good:
                calls[rel] = good
            wrong += [f"{rel}:{line}" for line in bad]
    assert wrong == []
    assert calls.get("src/ingest/pipeline.py") == 1


@pytest.mark.parametrize(
    "code",
    [
        "feedparser.parse(body)",
        "feedparser.api.parse(body)",
        "p = feedparser.parse",
        "run(feedparser.parse, body)",
        "from feedparser import parse",
        "import feedparser as fp",
        "import feedparser.api",
        "importlib.import_module('feedparser')",
    ],
)
def test_the_guard_sees_the_other_spellings(code):
    assert _departures(ast.parse(code))[1] == [1]
