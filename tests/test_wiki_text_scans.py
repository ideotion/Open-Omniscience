"""The wiki text readers that work by position give the answers of the patterns that describe them.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``src/wiki/corpus.py``, ``src/wiki/sections.py`` and ``src/wiki/located.py`` name, in a comment or docstring, the pattern each of their
readers stands for. Here each reader is compared with its pattern on written examples and on short random texts.
"""

from __future__ import annotations

import html
import random
import re

import pytest

from src.wiki import corpus, located, sections

_HEADING_LINE = re.compile(r"^=+\s*(.*?)\s*=+\s*$", re.M)
_SECTION_LINE = re.compile(r"^[ \t]*(={1,6})[ \t]*(.+?)[ \t]*=+[ \t]*$", re.M)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_REF = re.compile(r"<ref\b[^>]*?/>|<ref\b[^>]*>.*?</ref>", re.S | re.I)
_EXTERNAL = re.compile(r"\[(?:https?:)?//\S+\s*([^\]]*)\]")
_TEMPLATE_NAME = re.compile(r"\{\{\s*([^\n|{}]+?)\s*(?=\||\}\}|\n)")
_TEMPLATE_IN_NAME = re.compile(r"\{\{\s*[^\n|{}]*\{\{(?!\s*!\s*\}\})")

_PAGES = (
    "Lead.\n\n== History ==\nOld.\n\n=== Early years ===\n\nMore.\n== Odd ===\nx\n",
    "== Histoire ==\r\nTexte.\n==Géographie==\nTexte = égal\n",
    "== История ==\nТекст.\n\n==\nСсылки\n==\n",
    "== 歴史 ==\n本文\u3000\n=== 概要 ===\u3000\n",
    "== التاريخ ==\nنص.\n",
    "== इतिहास ==\nपाठ।\n===\n======= seven =======\n=a=\n= =\n==\n",
    "",
    "=",
    "==",
    " == indented ==\t\n",
)


def _random_texts(pieces: tuple[str, ...], n: int = 4000):
    rng = random.Random(20261224)
    for _ in range(n):
        yield "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))


def _headings_agree(text: str) -> None:
    assert corpus._unwrap_headings(text) == _HEADING_LINE.sub(r"\1", text), text
    got = [(h.start, h.end, h.level, h.title) for h in sections._headings(text)]
    assert got == [(m.start(), m.end(), len(m.group(1)), m.group(2)) for m in _SECTION_LINE.finditer(text)], text


@pytest.mark.parametrize("text", _PAGES)
def test_headings_on_written_pages(text):
    _headings_agree(text)


def test_headings_on_random_texts():
    for text in _random_texts(("=", "=", "=", " ", "\n", "a", "\t", "\r", "\u2028", "\u3000", "é ")):
        _headings_agree(text)


def test_references_comments_and_links_on_random_texts():
    pieces = ("[", "[[", "]", "]]", "|", "//", "[//", "https://", "a", " ", "\n", "<", ">", "<ref", "<REF>", "</ref>", "/>", "/", "<!--", "-->", "x=")
    for text in _random_texts(pieces):
        assert located.strip_one_block(text, located._COMMENT_OPEN, located._COMMENT_CLOSE) == _COMMENT.sub(" ", text), text
        assert located._drop_refs(text) == _REF.sub(" ", text), text
        assert located._unwrap_external_links(text) == _EXTERNAL.sub(r"\1", text), text


def test_links_in_a_page_body_on_random_texts():
    pieces = ("[", "[[", "]", "]]", "|", "[http://", "[https://a", "a", " ", "\n", "\u3000", "[[File:", "[[ Datei :", "[[Kategorie:", "[[b]]", "x")
    label, address = corpus._WIKI_SUBS[4][0], corpus._WIKI_SUBS[5][0]
    for text in _random_texts(pieces, 8000):
        for wiki in (None, "de"):
            assert corpus._drop_namespace_links(text, wiki) == corpus._ns_rule_for(wiki)[0].sub(" ", text), text
        assert corpus._label_web_links(text) == label.sub(r"\1", text), text
        assert corpus._drop_web_links(text) == address.sub(" ", text), text


def test_the_page_strip_goes_through_these_readers(monkeypatch):
    used = []
    for name in ("_drop_namespace_links", "_label_web_links", "_drop_web_links", "_unwrap_headings"):
        real = getattr(corpus, name)
        monkeypatch.setattr(corpus, name, lambda *a, _n=name, _r=real: (used.append(_n), _r(*a))[1])
    page = "== A ==\n[[File:x.jpg|b]] c [https://a.example d] e [https://a.example]"
    assert corpus.plain_from_wikitext(page) == "A\n c d e"
    assert used == ["_drop_namespace_links", "_label_web_links", "_drop_web_links", "_unwrap_headings"]


def test_character_numbers_are_read():
    for text in ("&#104;ouse", "&#0104;ouse", "&#x68;ouse", "&#99999999999;", "&amp;#104;", "a &# b", "&#0;"):
        assert located._unescape(text) == html.unescape(text), text


def test_template_names_on_random_texts():
    for text in _random_texts(("{", "{{", "}}", "}", "|", "\n", " ", "!", "Infobox museum", "a", "\u3000")):
        want = [(m.start(), m.group(1)) for m in _TEMPLATE_NAME.finditer(text) if m.group(1).strip()]
        assert [(s, n.strip()) for s, n in located._template_names(text)] == [(s, n.strip()) for s, n in want], text
        assert located._has_unreadable_template(text) == (_TEMPLATE_IN_NAME.search(text) is not None), text


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("12 [[High Street|High St]]<ref name=a/>, [[Rochester, Kent|Rochester]]<!-- x -->", "12 High St, Rochester"),
        ("5, rue Fixture<br />75001 [//example.org Paris]", "5, rue Fixture, 75001 Paris"),
        ("{{nowrap|ул. Ленина, 5}}\n\nМосква<REF>x</REF>", "ул. Ленина, 5, Москва"),
        ("東京都&nbsp;千代田区 1-1 <small>x</small>", "東京都 千代田区 1-1 x"),
    ],
)
def test_an_address_value_is_cleaned_as_before(raw, want):
    assert located.clean_value(raw) == want


def test_a_value_longer_than_the_cap_is_not_read(monkeypatch):
    raw = "12 High Street"
    monkeypatch.setattr(located, "MAX_RAW_VALUE_CHARS", len(raw))
    assert located.clean_value(raw) == raw
    assert located.clean_value(raw + "x") is None
    page = "{{Infobox museum\n| address = 12 High St\n| type = " + "museum " * 3 + "\n| coordinates = {{coord|51|0}}\n}}"
    assert located.page_addresses("en", page) == {"skip": "type_not_on_the_list"}, "what a home field too long to read says is not known"
    page = "{{Infobox museum\n| type = museum\n| use = museum\n| status = open\n| address = 12 High St\n}}"
    monkeypatch.setattr(located, "MAX_RAW_VALUE_CHARS", 16)
    assert "candidates" in located.page_addresses("en", page), "the fields together are within the cap"
    monkeypatch.setattr(located, "MAX_RAW_VALUE_CHARS", 15)
    assert located.page_addresses("en", page) == {"skip": "type_not_on_the_list"}, "each is within the cap, together they are not"
    assert located.page_addresses("en", "[[Category:Towns in A]] [[Category:Towns in B]]") == {"skip": "type_not_on_the_list"}
