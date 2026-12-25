"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1261 (Plan 12-22, from the row 1256/1257 reads): a bidi or other invisible control typed into a query, or held by a
ring's expanded terms, reached the methods appendix as typed and could reorder or hide what a reader of the published
text sees. Every such control is now shown as a visible escape (``<U+202E>``); the zero-width joiner and non-joiner,
which shape letters in Persian, Indic scripts and emoji, are kept. The review's half is in evidence_review_node_test.js.
"""

from __future__ import annotations

import re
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
    assert "vote<U+202E> AND x" in md and "case\\<U+2067\\> name" in md


def test_invisible_letters_and_fetched_provenance_cells_are_shown_too():
    for ch in "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180f\u3164\uffa0":
        assert _one_line(f"a{ch}b") == f"a<U+{ord(ch):04X}>b"
    assert _one_line("\u2764\ufe0f") == "\u2764\ufe0f", "an emoji variation selector hides nothing and is kept"

    class _Src:
        name = "So\u202eurce"

    class _Art:
        id, hash, content, published_at, source = 1, "ab", "body", None, _Src()
        title = "Real\u202e title\n| 2 | fake |"
        url = "https://e.example/\u2066x"

    md = build_methods_markdown([_Art()], query="q", case_name=None, notes=None, corpus_total=1,
                                corpus_range=(None, None))
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert "Real\\<U+202E\\> title \\| 2 \\| fake \\|" in row, row
    assert "So\\<U+202E\\>urce" in row and "/<U+2066>x`" in row
    assert len(re.findall(r"(?<!\\)\|", row)) == 8, "seven cells: a backslash or pipe in a title cannot add a column"
    assert not any(x.startswith("| 2 |") for x in md.splitlines()), "a title cannot add a table row"
    assert "invisible characters shown as <U+code> except those that shape letters and emoji; the evidence bundle holds the exact text" in md


def test_hidden_fillers_and_misplaced_selectors_are_shown_and_real_ones_kept():
    """Second early security read: hidden data in variation selectors, reserved ignorables, blank glyphs, a joiner in a
    Latin word."""
    for ch in "\u2065\u2800\ufff0\U00016fe4\U0001d159\U000e0002\U000e01f0\U000e0041":
        assert _one_line(f"a{ch}b") == f"a<U+{ord(ch):04X}>b", hex(ord(ch))
    assert _one_line("a\U000e0100\U000e0101b") == "a<U+E0100><U+E0101>b", "selectors after a letter carry hidden data"
    assert _one_line("a\ufe0fb") == "a<U+FE0F>b" and _one_line("cli\u200dmate") == "cli<U+200D>mate"
    assert _one_line("\u200cx") == "<U+200C>x"
    for kept in ("\u845b\U000e0100\u57ce", "1\ufe0f\u20e3", "\u2764\ufe0f", "\U0001f468\u200d\U0001f469\u200d\U0001f467",
                 "\U0001f3f3\ufe0f\u200d\U0001f308", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"):
        assert _one_line(kept) == kept, ascii(kept)
    assert _one_line("\u845b\U000e0100\U000e0101") == "\u845b\U000e0100<U+E0101>", "one selector, not a run of them"


_FLAGS = tuple("\U0001f3f4" + "".join(chr(0xE0000 + ord(c)) for c in code) + "\U000e007f"
               for code in ("gbeng", "gbsct", "gbwls"))


def test_drawn_signs_real_flags_and_persian_suffixes_are_not_escaped():
    """Third read: characters a reader sees must not be printed as hidden ones."""
    for kept in ("\u2139\ufe0f Info", "\u0642\u0627\u0644 \u06dd", "\u0601 5", "#\ufe0f\u20e3",
                 "PDF\u200c\u0647\u0627\u06cc", "1\u200c\u0627\u0645", *_FLAGS):
        assert _one_line(kept) == kept, ascii(kept)
    for flag in (_FLAGS[0][:-1], "\U0001f3f4\U000e0061\U000e007f", "x" + _FLAGS[0][1:]):
        assert "<U+E00" in _one_line(flag), "only the three real flags keep their tag characters"


def test_runs_of_joiners_and_selectors_after_punctuation_are_shown():
    assert _one_line("\u0436\u200d\u200c\u200db") == "\u0436\u200d<U+200C><U+200D>b", "a run could carry hidden data"
    assert _one_line("a.\ufe00b") == "a.<U+FE00>b" and _one_line("a\u200cb") == "a<U+200C>b"


def test_text_that_reads_as_an_escape_is_told_from_an_escape():
    assert _one_line("a<U+202E>b") == "a<U+003C>U+202E>b" != _one_line("a\u202eb")
    assert _one_line("a <U+ b> <b>") == "a <U+ b> <b>"


def test_an_address_with_an_invisible_character_is_code_never_a_link():
    from src.reporting.methods import _url_cell

    assert _url_cell("https://e.example/\u202ex") == "`https://e.example/<U+202E>x`"
    for ch in "\u3164\u034f\u2800\u200d\ufe0f\U000e0100":  # invisible, though not controls: a renderer would show nothing
        assert _url_cell(f"https://e.example/a{ch}b") == f"`https://e.example/a<U+{ord(ch):04X}>b`", hex(ord(ch))
    # a stored text that reads as an escape is told from one, in a code cell too
    assert _url_cell("https://e.example/<U+202E>") == "`https://e.example/<U+003C>U+202E>`"
    assert _url_cell("https://e.example/a|\u202eb") == "`https://e.example/a`\\|`<U+202E>b`"


def test_an_odd_hash_a_blank_title_and_an_empty_value_are_shown():
    class _Art:
        id, published_at, source, title, url, content = 1, None, None, "\u00a0", "https://e.example/a_b", "body"
        hash = "ab` | ![x](http://e.example/) \u202e"

    md = build_methods_markdown([_Art()], query="q", case_name="Budget ##", notes=None, corpus_total=1,
                                corpus_range=(None, None))
    assert md.splitlines()[0].endswith("Budget \\#\\#")
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert "(untitled)" in row and "<U+202E>" in row and "\u202e" not in row, row
    assert _code_span("") == "`(empty)`"
