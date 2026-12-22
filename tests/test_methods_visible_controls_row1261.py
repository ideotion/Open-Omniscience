"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1261 (Plan 12-22, from the row 1256/1257 reads): a bidi or other invisible control typed into a query, or held by a
ring's expanded terms, reached the methods appendix as typed and could reorder or hide what a reader of the published
text sees. Every such control is now shown as a visible escape (``<U+202E>``); the zero-width joiner and non-joiner,
which shape letters in Persian, Indic scripts and emoji, are kept. The review's half is in evidence_review_node_test.js.
"""

from __future__ import annotations

import unicodedata

from src.reporting.methods import _code_span, _one_line, _reading_lines, build_methods_markdown

_INVISIBLE = ("\u202e", "\u202d", "\u2066", "\u2067", "\u2068", "\u2069", "\u200e", "\u200f", "\u061c", "\u200b",
              "\u2060", "\ufeff", "\u00ad", "\x1b", "\x07", "\ud800")


def _hidden(text: str) -> list[str]:
    return [c for c in text if c not in "\u200c\u200d" and unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp")
            and c != "\n"]


def test_every_invisible_control_is_shown_as_an_escape():
    for ch in _INVISIBLE:
        out = _one_line(f"a{ch}b")
        assert out == f"a<U+{ord(ch):04X}>b", (hex(ord(ch)), out)
    assert _one_line("a\tb") == "a b", "a tab reads as the space FTS reads it as"
    assert _one_line("\u0915\u094d\u200d\u0937") == "\u0915\u094d\u200d\u0937", "a joiner shapes letters and is kept"
    assert _code_span("x\u202ey") == "`x<U+202E>y`"


def test_the_appendix_publishes_no_control_from_the_query_or_the_reading():
    reading = {"expand": True, "near": 10, "near_in_query": [],
               "expanded_terms": [{"term": "cli\u202emate", "languages": {"fr": ["cli\u2069mat"]}}],
               "not_expanded_several_senses": ["ba\u200bnk"], "not_expanded_single_letter": ["\u2066d"],
               "not_widened": {"phrases": ["sea\u202dlevel x"], "prefixes": ["ab\x1b*"], "near_groups": ["a\u2067 b"]}}
    text = "\n".join(_reading_lines(reading))
    assert not _hidden(text), [hex(ord(c)) for c in _hidden(text)]
    assert "cli<U+202E>mate" in text and "cli<U+2069>mat" in text and "ba<U+200B>nk" in text
    md = build_methods_markdown([], query="vote\u202e AND x", case_name="case\u2067 name", notes=None, corpus_total=0,
                                corpus_range=(None, None))
    assert not _hidden(md), [hex(ord(c)) for c in _hidden(md)]
    assert "vote<U+202E> AND x" in md and "case<U+2067> name" in md
