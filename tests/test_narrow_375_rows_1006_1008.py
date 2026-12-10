"""Rows 1006 to 1008: at 375 px nothing in Settings widens the page.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Measured in Chromium at 375 px (2026-12-10, a plaintext seeded store, the default catalogue's 100 sources): Settings -> Advanced ->
Sources was 750 px wide, because the ``.sr-only`` "Actions" label in the last header cell of ``#src-table`` sat at its STATIC position
(the table's scroll box is not positioned, so it was not the label's containing block) and stuck out past the viewport. With the
insets below the page was 375 px wide and no ``.sr-only`` element on any main tab or Settings category reached past the viewport, in
English and in Arabic. About twenty tables put an ``.sr-only`` label in a header cell, most inside a scroll box, so the fix is the
class inside table cells, not each table. Outside table cells the class keeps no insets (Opus read of #2674: a screen
reader that scrolls to what it reads would be sent to the containing block's corner).
"""

from __future__ import annotations

from tests.js_source_helper import css_rule, read_static


def test_the_visually_hidden_class_is_pinned_by_its_insets_inside_table_cells_only():
    import re

    css = read_static("app.css")
    rule = css_rule(css, ".sr-only").replace(" ", "")
    assert "position:absolute" in rule, rule
    for kept in ("width:1px", "height:1px", "overflow:hidden", "clip:rect(0,0,0,0)", "white-space:nowrap"):
        assert kept in rule, kept
    # Outside a table cell the box keeps its static position: a screen reader that scrolls to what it reads is not sent to the top.
    assert not re.search(r"(^|;|{)(top|left):0", rule), "insets on every .sr-only move each one to its containing block's corner"
    cells = css_rule(css, "th .sr-only, td .sr-only").replace(" ", "")
    assert re.search(r"(^|;|{)top:0", cells) and re.search(r"(^|;|{)left:0", cells), (
        "without insets an absolute label in a header cell sits where it would have been, and can widen the page"
    )


def test_row_1007_the_topic_discovery_switch_wraps_instead_of_widening_the_safety_panel():
    """Settings -> Advanced -> Safety measured 501 px wide at 375 px: the switch's box was ``flex:0 0 auto`` (never shrinks), and its
    sentence grew after 0.5.0. Measured after: 375 px."""
    import re

    html = read_static("index.html")
    m = re.search(r'<div style="([^"]*)">\s*<label[^>]*>\s*<input type="checkbox" id="discovery-external"', html)
    assert m, "the topic-discovery switch moved"
    style = m.group(1).replace(" ", "")
    assert "flex:00auto" not in style and "min-width:0" in style, style
    # The label stays as wide as its text: a click in the empty row beside it must not turn on an egress switch.
    label = re.search(r'<label style="([^"]*)">\s*<input type="checkbox" id="discovery-external"', html)
    assert label and "display:inline-flex" in label.group(1).replace(" ", ""), label and label.group(1)


def test_row_1008_the_manual_update_steps_scroll_inside_their_box():
    """Settings -> Advanced -> Update measured 866 px wide at 375 px: the manual steps are a ``<pre>`` (commands, one per line, never
    wrapped) that stood out of its box. Measured after: 375 px."""
    rule = css_rule(read_static("app.css"), "#upd-manual pre").replace(" ", "")
    assert "overflow-x:auto" in rule and "max-width:100%" in rule, rule
