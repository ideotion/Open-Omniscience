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
    assert "vote<U+202E> AND x" in md and "case&lt;U+2067&gt; name" in md


def test_invisible_letters_and_fetched_provenance_cells_are_shown_too():
    for ch in "\u034f\u115f\u1160\u17b4\u17b5\u180b\u180f\u3164\uffa0":
        assert _one_line(f"a{ch}b") == f"a<U+{ord(ch):04X}>b"
    assert _one_line("\u2764\ufe0f") == "\u2764\ufe0f", "an emoji variation selector hides nothing and is kept"

    class _Src:
        name = "So\u202eurce"

    class _Art:
        id, hash, published_at, source = 1, "ab", None, _Src()
        title = "Real\u202e title\n| 2 | fake |"
        url = "https://e.example/\u2066x"

    md = build_methods_markdown([_Art()], query="q", case_name=None, notes=None, corpus_total=1,
                                corpus_range=(None, None))
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert "Real&lt;U+202E&gt; title \\| 2 \\| fake \\|" in row, row
    assert "So&lt;U+202E&gt;urce" in row and "/<U+2066>x`" in row
    assert len(re.findall(r"(?<!\\)\|", row)) == 7, "six cells: a backslash or pipe in a title cannot add a column"
    assert not any(x.startswith("| 2 |") for x in md.splitlines()), "a title cannot add a table row"
    assert "invisible characters shown as <U+code>; the evidence bundle holds the exact text" in md


def test_a_cell_writes_pipes_backslashes_and_markup_as_entities():
    from src.reporting.methods import _cell

    assert _cell("a\\|b <a href=x>t</a> & c") == "a&#92;\\|b &lt;a href=x&gt;t&lt;/a&gt; & c"
    assert _cell("https://e.example/a?b=1&c=%20#f") == "https://e.example/a?b=1&c=%20#f", "a URL stays copyable"
    assert _cell("x&#124;y &amp;") == "x&amp;#124;y &amp;amp;", "an entity in a title prints as typed"
    assert _cell("![](https://t.example/p.png) [x](https://e.example)") == (
        "!&#91;&#93;(https://t.example/p.png) &#91;x&#93;(https://e.example)"), "no image or link from a title"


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


def test_the_case_name_cannot_add_markup_to_the_heading_and_no_mark_vanishes():
    from src.reporting.methods import _cell

    md = build_methods_markdown([], query="q", case_name="A &#x202E;evil <!-- hid --> ![p](https://t.example/p.png)",
                                notes=None, corpus_total=0, corpus_range=(None, None))
    head = md.splitlines()[0]
    assert "&amp;#x202E;evil &lt;!-- hid --&gt; !&#91;p&#93;(https://t.example/p.png)" in head, head
    assert _cell("__init__ 2*3*4 `x`") == "&#95;&#95;init&#95;&#95; 2&#42;3&#42;4 &#96;x&#96;"
    assert _cell("~~gone~~") == "&#126;&#126;gone&#126;&#126;"
    assert _cell("https://e.example/~user/a_b_c?x=1&y=2") == "https://e.example/~user/a_b_c?x=1&y=2", "stays copyable"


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


def test_an_address_stays_exact_in_a_code_span():
    from src.reporting.methods import _address_cell

    for url in ("https://en.wikipedia.org/wiki/Mercury_(planet)", "https://fr.example/Caf%C3%A9_%C3%A9?x=1&lang=fr&_t=3",
                "http://e.example/_next/a*b~c~d[1]", "https://e.example/%E2%80%AEfdp.exe", "https://e.example/&#x202E;gnp",
                "http\u017f://x/![p](https://t.example/p.png)", "https://e.example/><img src=x>", "javascript:alert(1)"):
        assert _address_cell(url) == f"`{url}`"
    assert _address_cell("https://e.example/`x") == "``https://e.example/`x``"
    assert _address_cell("https://e.example/\u202ex") == "`https://e.example/<U+202E>x`"
    assert _address_cell("https://e.example/a|b_") == "https://e.example/a\\|b&#95;" and _address_cell("") == ""


def test_a_closing_run_of_hashes_an_odd_hash_and_an_empty_value_are_shown():
    class _Art:
        id, published_at, source, title, url = 1, None, None, "\u00a0", "https://e.example/a_b"
        hash = "ab` | ![x](http://e.example/) \u202e"

    md = build_methods_markdown([_Art()], query="q", case_name="Budget ##", notes=None, corpus_total=1,
                                corpus_range=(None, None))
    assert md.splitlines()[0].endswith("Budget &#35;&#35;")
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert "(untitled)" in row and "![" not in row and "\u202e" not in row, row
    assert len(re.findall(r"(?<!\\)\|", row)) == 7
    assert _code_span("") == "`(empty)`"


def test_a_long_case_name_costs_linear_time():
    import time

    from src.reporting.methods import _heading

    t0 = time.perf_counter()
    assert _heading("#" * 200_000 + "x").endswith("#x")
    assert time.perf_counter() - t0 < 5, "a pattern that rescans each run took minutes here"
