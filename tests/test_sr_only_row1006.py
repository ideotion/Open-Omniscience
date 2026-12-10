"""Row 1006: a visually hidden label must never widen the page.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Measured in Chromium at 375 px (2026-12-10, a plaintext seeded store, the default catalogue's 100 sources): Settings -> Advanced ->
Sources was 750 px wide, because the ``.sr-only`` "Actions" label in the last header cell of ``#src-table`` sat at its STATIC position
(the table's scroll box is not positioned, so it was not the label's containing block) and stuck out past the viewport. With the
insets below the page was 375 px wide and no ``.sr-only`` element on any main tab or Settings category reached past the viewport, in
English and in Arabic. About twenty tables put an ``.sr-only`` label in a header cell, most inside a scroll box, so the fix is the
class itself, not each table.
"""

from __future__ import annotations

from tests.js_source_helper import css_rule, read_static


def test_the_visually_hidden_class_is_pinned_by_its_insets():
    rule = css_rule(read_static("app.css"), ".sr-only").replace(" ", "")
    assert "position:absolute" in rule, rule
    assert "top:0" in rule and "left:0" in rule, "without insets an absolute box sits where it would have been, and can widen the page"
    for kept in ("width:1px", "height:1px", "overflow:hidden", "clip:rect(0,0,0,0)", "white-space:nowrap"):
        assert kept in rule, kept
