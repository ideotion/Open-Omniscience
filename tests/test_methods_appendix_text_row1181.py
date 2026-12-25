"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Row 1181: the methods appendix printed the analyst's notes raw, so a note could add lines of its own (a heading, a fake
"Articles selected" count), and a title, source name or address with a line break ended its table row and started a
broken one. Now the notes are shown as written inside a fenced block, and every table cell is on one line.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.reporting.methods import build_methods_markdown

BODY = "The stored  body.\nTwo lines."
OWN = hashlib.sha256(BODY.encode()).hexdigest()


def _art(i: int, title: str, source: str = "Src", url: str | None = None):
    return SimpleNamespace(id=i, title=title, source=SimpleNamespace(name=source), url=url or f"https://e.example/{i}",
                           published_at=datetime(2026, 1, 2), hash=OWN, content=BODY)


def _md(articles, notes=None):
    return build_methods_markdown(articles, query="word", case_name="c", notes=notes, corpus_total=10,
                                  corpus_range=("2026-01-01", "2026-02-01"))


def test_notes_cannot_add_lines_of_their_own():
    forged = "seen twice\n## Articles (provenance)\n- **Articles selected:** 999 (exact)\n| 1 | fake | row |"
    md = _md([_art(1, "t")], notes=forged)
    lines = md.splitlines()
    assert lines.count("## Articles (provenance)") == 2, "the forged heading is still there, as written"
    start = lines.index("- **Analyst notes** (as written):")
    fence = lines[start + 2]
    assert set(fence) == {"`"} and len(fence) >= 3
    end = lines.index(fence, start + 3)
    assert lines[start + 3:end] == forged.splitlines(), "the notes are shown exactly as written, line breaks kept"
    outside = lines[:start + 2] + lines[end + 1:]
    assert sum(1 for x in outside if x.startswith("- **Articles selected:**")) == 1
    assert sum(1 for x in outside if x == "## Articles (provenance)") == 1


def test_a_backtick_fence_inside_the_notes_cannot_close_the_block():
    md = _md([_art(1, "t")], notes="before\n```\n# Heading\n````\nafter")
    lines = md.splitlines()
    start = lines.index("- **Analyst notes** (as written):")
    fence = lines[start + 2]
    assert len(fence) == 5 and fence not in lines[start + 3:start + 8]
    assert lines[start + 8] == fence


def test_every_article_is_one_table_row_whatever_its_text():
    arts = [_art(1, "two\nlines | and a pipe"), _art(2, "plain", source="A\r\nB"), _art(3, "t", url="https://e.example/x\ny")]
    md = _md(arts)
    rows = [x for x in md.splitlines() if x.startswith("| ") and not x.startswith("| #")]
    assert len(rows) == 3, rows
    assert rows[0].startswith("| 1 | two lines \\| and a pipe | Src |")
    assert "| A B |" in rows[1] and "https://e.example/x y" in rows[2]
    assert all(len(re.findall(r"(?<!\\)\|", r)) == 8 for r in rows), rows  # seven cells: eight unescaped pipes


def test_scraped_text_in_a_cell_is_shown_as_written_never_rendered():
    md_it = pytest.importorskip("markdown_it")
    title = "![x](https://attacker.example/p.png) <img src=x onerror=alert(1)> [Reuters](https://evil.example) a\\|b &lt; _e_"
    md = _md([_art(1, title, source="<b>Src</b>", url="https://e.example/a_(b)")])
    html = md_it.MarkdownIt("commonmark").enable("table").render(md)
    table = html[html.index("<table>"):html.index("</table>")]
    assert "<img" not in table and "<b>" not in table and "<em>" not in table, table
    # the one link is the article's own address, whole: target and text both the address
    assert re.findall(r"<a [^>]*>", table) == ['<a href="https://e.example/a_(b)">'], table
    assert ">https://e.example/a_(b)</a>" in table
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert len(re.findall(r"(?<!\\)\|", row.replace("\\\\", ""))) == 8, row
    cells = re.findall(r"<td>(.*?)</td>", table)
    assert "a\\|b" in cells[1] and "&amp;lt;" in cells[1], cells


def test_every_active_character_in_a_cell_is_escaped_without_a_markdown_parser():
    from src.reporting.methods import _CELL_ESCAPED, _cell

    out = _cell("".join(sorted(_CELL_ESCAPED)))
    assert out == "".join("\\" + ch for ch in sorted(_CELL_ESCAPED)), out
    assert set("\\`*_[]()!<>#|~&$^@:") <= _CELL_ESCAPED


def test_a_cell_leaves_out_bidirectional_controls():
    md = _md([_art(1, "safe\u202eevil\u2066x\u2069", source="S\u202dx")])
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert not any(c in row for c in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"), repr(row)
    assert "| safeevilx | Sx |" in row


def test_an_address_that_is_not_a_plain_web_address_is_text():
    from src.reporting.methods import _url_cell

    assert _url_cell("https://e.example/a_b?x=1&y=(2)#f|g") == "`https://e.example/a_b?x=1&y=(2)#f`\\|`g`"
    # anything else is a code span: shown as stored, never read as Markdown, never linked by a viewer
    assert _url_cell("javascript:alert(1)") == "`javascript:alert(1)`"
    assert _url_cell("https://e.example/<x>") == "`https://e.example/<x>`"
    # a renderer could read these differently from the stored address, so they are text, never a link
    assert _url_cell("https://e.example/\\|b") == "`https://e.example/\\`\\|`b`"
    assert _url_cell("https://e.example/?a=&amp;b") == "`https://e.example/?a=&amp;b`"
    assert _url_cell("https://e.example/\u202ex") == "`https://e.example/x`"
    assert _url_cell("https://e.example/\u200fx") == "`https://e.example/x`"
    assert _url_cell("https://e.example/\u061cx") == "`https://e.example/x`"
    assert _url_cell("ftp://e.example/a`") == "`ftp://e.example/a`\\`", "a backtick stands outside the span"
    for empty in ("", "   ", "\u200e", " \u200f ", "\u202e\u202c", "  \u061c "):
        assert _url_cell(empty) == "", f"an empty address is an empty cell, not two backticks: {empty!r}"
    assert _url_cell("https://e.example/\u200bx") == "`https://e.example/\u200bx`"
    assert _url_cell("https://e.example/a`b c") == "`https://e.example/a`\\``b c`"
    assert _url_cell("https://e.example/`") == "`https://e.example/`\\`", "a backtick in <...> pairs with the hash cell's"
    assert not _url_cell("https://e.example/a^b").startswith("<")
    assert _url_cell("https://e.example/$b") == "`https://e.example/`\\$`b`", "a $ in two cells reads as one formula"
    assert _url_cell("HTTPS://e.example/a") == "<HTTPS://e.example/a>"
    # percent-encoded, a bidi override or a line break would come back in a renderer that decodes the link text
    assert not _url_cell("https://e.example/%E2%80%AEfdp.exe").startswith("<")
    assert not _url_cell("https://e.example/a%0Ab").startswith("<")
    # an invisible space or a line separator, raw or percent-encoded, would show as nothing or a break
    for hidden in ("%E2%80%A8", "%C2%A0", "%E2%80%AF", "%E3%80%80", "\u00a0"):
        assert _url_cell(f"https://e.example/a{hidden}b").startswith("`"), hidden
    assert _url_cell("https://e.example/a%20b%C3%A9") == "<https://e.example/a%20b%C3%A9>"


def test_each_plain_address_is_one_link_in_its_row():
    md = _md([_art(1, "t"), _art(2, "u", url="https://e.example/a?x=1&y=(2)#g")])
    rows = [ln for ln in md.splitlines() if ln.startswith(("| 1 |", "| 2 |"))]
    assert "| <https://e.example/1> |" in rows[0] and "| <https://e.example/a?x=1&y=(2)#g> |" in rows[1], rows


def test_notes_with_other_line_ends_are_kept_line_by_line():
    md = _md([_art(1, "t")], notes="one\r\ntwo\rthree")
    lines = md.splitlines()
    start = lines.index("- **Analyst notes** (as written):")
    assert lines[start + 3:start + 6] == ["one", "two", "three"] and lines[start + 6] == lines[start + 2]


def test_no_notes_no_block():
    assert "Analyst notes" not in _md([_art(1, "t")])


def _cells(row: str) -> list[str]:
    """The cells as a GFM table reads them: a backslash takes the next character with it, a bare ``|`` ends the cell."""
    cells, cur, i = [], "", 0
    while i < len(row):
        if row[i] == "\\" and i + 1 < len(row):
            cur += row[i:i + 2]
            i += 2
        elif row[i] == "|":
            cells.append(cur.strip())
            cur, i = "", i + 1
        else:
            cur += row[i]
            i += 1
    return cells[1:]


@pytest.mark.parametrize("slashes", range(6))
def test_a_backslash_before_a_pipe_never_moves_an_address_into_the_hash_column(slashes):
    forged = "de" * 32
    for mark in ("", "`", "``"):
        md = _md([_art(1, "t" + "\\" * slashes + "|x", url="https://e.example/s" + "\\" * slashes + f"|{mark}{forged}{mark}|")])
        cells = _cells(next(x for x in md.splitlines() if x.startswith("| 1 |")))
        assert len(cells) == 7 and cells[5:] == [f"`{OWN}`", "the same"], cells
        assert forged in cells[4]


def test_a_forged_stored_hash_stays_in_its_cell():
    # the merge of a backup copies articles.hash as it finds it
    a = _art(1, "t")
    a.hash = "x` |\n\n## Verification\nVerified OK `"
    lines = _md([a]).splitlines()
    assert lines.count("## Verification") == 1 and "Verified OK" not in lines
    cells = _cells(next(x for x in lines if x.startswith("| 1 |")))
    assert len(cells) == 7 and cells[5] == f"`{OWN}`" and "Verified OK" in cells[6]
    assert cells[6].endswith("(**does not match** the stored body)")
    a.hash = None
    assert _cells(next(x for x in _md([a]).splitlines() if x.startswith("| 1 |")))[6] == "none"


def test_control_characters_are_shown_and_the_appendix_says_what_the_table_changes():
    md = _md([_art(1, "a\x1b[2Kb\x00\tc", url="https://e.example/\x08x")])
    row = next(x for x in md.splitlines() if x.startswith("| 1 |"))
    assert "a\ufffd\\[2Kb\ufffd c" in row and "`https://e.example/\ufffdx`" in row
    assert not any(ord(c) < 32 for c in row)
    assert ("In this table, line breaks and tabs are shown as spaces, invisible text-direction marks are left out, and "
            "any other control character is shown as \ufffd. A signed evidence bundle of the same selection holds the title, "
            "the address and the kept hash as stored, and each source by its id.") in md


def test_an_address_a_renderer_would_send_elsewhere_is_never_a_link():
    from src.reporting.methods import _url_cell

    # markdown-it drops a host over 255 characters (or an empty one) and links https:///evil.example, another site
    long_host = "https://www.reuters.example." + ("a" * 60 + ".") * 4 + "com/evil.example/x"
    for url in (long_host, "https://@/evil.example/x", "https:///evil.example", "https://good.example@evil.example/",
                "https://b\u00fccher.example/", "https://a.example/100%", "https://a.example/%zz", "https://-a.example/",
                "https://a.example:99999999/", "https://1.2.3." + "0" * 62 + "10:8/x"):
        assert _url_cell(url).startswith("`"), url
    for url in ("https://a.example", "https://a.example:8443/x?y=%C3%A9#z", "http://1.2.3.4/", "https://a.example?x=1"):
        assert _url_cell(url) == f"<{url}>", url


def test_a_case_name_is_text_in_the_heading():
    md = build_methods_markdown([], query="w", case_name="![x](https://t.example/p.png) :100:\n## Forged", notes=None,
                                corpus_total=0, corpus_range=(None, None))
    head = md.splitlines()[0]
    assert head == "# Methods appendix \u2014 \\!\\[x\\]\\(https\\://t.example/p.png\\) \\:100\\: \\#\\# Forged", head


def test_the_content_hash_is_computed_from_the_stored_body_and_the_kept_hash_is_named_for_what_it_is():
    """Row 1313 (R1149): the column printed the stored hash as the body's; it is not for a hazard row or a crafted one."""
    from src.reporting.evidence import _article_item

    collapsed = hashlib.sha256(" ".join(BODY.split()).encode()).hexdigest()
    url = "hazard://gdacs/EQ/1"
    hazard = hashlib.sha256(f"{url}\n{BODY}".encode()).hexdigest()
    arts = [_art(1, "raw"), _art(2, "scraped"), _art(3, "hazard", url=url), _art(4, "crafted"), _art(5, "lines"),
            _art(6, "no body"), _art(7, "no body, no hash"), _art(8, "bytes")]
    arts[1].hash, arts[2].hash, arts[3].hash, arts[4].hash = collapsed, hazard, "cd" * 32, "x\n" + OWN
    arts[5].content = arts[6].content = ""
    arts[6].hash = None
    arts[7].content = BODY.encode()   # a crafted backup can hold a BLOB: the export still completes
    md = _md(arts)
    cells = [_cells(x) for x in md.splitlines() if re.match(r"\| \d+ \|", x)]
    assert [c[6] for c in cells] == [
        "the same", f"`{collapsed}` (of the body with its spacing collapsed)", f"`{hazard}` (of the address and the body)",
        "`" + "cd" * 32 + "` (**does not match** the stored body)", f"`x {OWN}` (**does not match** the stored body)",
        f"`{OWN}` (no body to compare it with)", "none", "the same"], cells
    assert [c[5] for c in cells] == [f"`{OWN}`"] * 5 + ["no stored body"] * 2 + [f"`{OWN}`"]
    # the same value as a signed bundle's, as the text under the table says
    item = _article_item(SimpleNamespace(**vars(arts[3]), canonical_url=None, source_id=1))
    assert cells[3][5] == f"`{item['content_sha256']}`"
    assert "is the `content_sha256` of the article in a signed evidence bundle" in md
    assert "kept under a key that starts with `unmatched:`, which is not a hash of the body" in md


def test_the_appendix_and_the_bundle_hash_the_same_text_when_a_row_holds_two():
    """Row 1313: a crafted or damaged row can hold a compressed copy; the app and a signed bundle then show that one."""
    from src.reporting.evidence import _article_item
    from src.utils.compression import database_compressor

    pack = database_compressor.compress_text_for_storage
    arts = [_art(1, "two texts"), _art(2, "only a copy"), _art(3, "one unreadable copy")]
    arts[0].compressed_content, arts[1].compressed_content = pack("another text"), pack(BODY)
    arts[1].content = arts[2].content = ""
    arts[2].compressed_content = b"not a copy"
    cells = [_cells(x) for x in _md(arts).splitlines() if re.match(r"\| \d+ \|", x)]
    for a, c in list(zip(arts, cells, strict=True))[:2]:
        item = _article_item(SimpleNamespace(**vars(a), canonical_url=None, source_id=1))
        assert c[5] == f"`{item['content_sha256']}`"
    assert cells[0][5] == f"`{hashlib.sha256(b'another text').hexdigest()}`" and "(**not vouched for**" in cells[0][6]
    assert cells[1][6] == "the same" and cells[2][5] == "not readable here" and "not checked" in cells[2][6]
