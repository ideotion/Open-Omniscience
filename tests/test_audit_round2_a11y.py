"""Audit 0.7, round 2, the accessibility rows (1041, 1042, 1043, 1044, 1071).

- 1041: every element that acts on a click and is not a control is reachable by keyboard (tabindex, Enter and Space
  bound to the same action); a ratchet over the whole UI keeps it so, with the few exceptions named.
- 1042: every dialog has an accessible name; the AI-egress dialog is named by the heading it shows.
- 1043: the paused activity chip uses the text-safe red.
- 1044: the OpenStreetMap note's link is underlined.
- 1071: the rotating Leads carousel is no live region while it rotates by itself, and does not rotate by itself for a
  person who asked for reduced motion.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.js_source_helper import function_body, read_static

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"

_CLICKABLE = re.compile(
    r"<(div|span|tr|td|li|h[1-6]|p|b|strong|img|label|i|em|small|section|article)\b([^<>]*?)data-on-click=", re.S
)
# Elements that take a click but are no action of their own, each with why.
_NOT_AN_ACTION = {
    ("app-markets.js", "ooStop(event)"),  # stops a click inside a card from reaching the card; no action of its own
    ("index.html", "ooBodyClass('nav-open', false)"),  # the scrim behind the open sidebar; Escape and the menu close it
    ("index.html", "closePalette()"),  # the overlay behind the command palette; Escape closes it
}


def _sites():
    for path in sorted(list(_STATIC.glob("*.js")) + [_STATIC / "index.html"]):
        src = path.read_text(encoding="utf-8")
        for m in _CLICKABLE.finditer(src):
            rest = src[m.end() : m.end() + 600]
            tag = m.group(2) + "data-on-click=" + rest[: rest.find(">")]
            call = re.match(r"""data-on-click=(["'])(.*?)\1""", "data-on-click=" + rest, re.S)
            yield path.name, src[: m.start()].count("\n") + 1, tag, (call.group(2) if call else "")


def test_every_clickable_element_is_reachable_by_keyboard():
    missing = []
    for name, line, tag, call in _sites():
        if (name, call) in _NOT_AN_ACTION:
            continue
        # Focusable, and a key binding of its own (Enter and Space here; a menu item's Enter, a flip card's own key
        # handler; the agenda title builds its literal keydown attribute per branch, ${keyExpr}).
        if 'tabindex="0"' not in tag or not ("data-on-keydown=" in tag or "${keyExpr}" in tag):
            missing.append(f"{name}:{line} {call[:60]}")
    assert not missing, missing


def test_the_named_exceptions_still_exist():
    seen = {(name, call) for name, _line, _tag, call in _sites()}
    assert seen >= _NOT_AN_ACTION, _NOT_AN_ACTION - seen


def test_every_dialog_has_an_accessible_name():
    html = read_static("index.html")
    ids = set(re.findall(r'\bid="([\w-]+)"', html))
    for m in re.finditer(r'<dialog id="([\w-]+)"([^>]*)>', html):
        ref = re.search(r'aria-labelledby="([\w-]+)"', m.group(2))
        assert ref or "aria-label=" in m.group(2), f"dialog {m.group(1)} has no accessible name"
        if ref:
            assert ref.group(1) in ids, f"dialog {m.group(1)} names a missing element {ref.group(1)}"
    for consent in ("net-consent", "ai-egress-consent"):
        assert f'<dialog id="{consent}" aria-labelledby=' in html


def test_the_ai_egress_dialog_is_named_by_the_heading_it_shows():
    core = read_static("app-core.js")
    assert 'dlg.setAttribute("aria-labelledby", needsWindow ? "ai-eg-h-off" : "ai-eg-h-on");' in core


def test_the_paused_chip_uses_the_text_safe_red_and_the_osm_link_is_underlined():
    css = read_static("app.css")
    assert ".activity.paused #activity-label, .activity.paused .act-host { color:var(--err-text, var(--err)); }" in css
    assert "#oomap-osm-vintage a { text-decoration:underline; }" in css


def test_the_carousel_is_no_live_region_while_it_rotates_by_itself():
    home = read_static("app-home.js")
    start = function_body(home, "_carStart")
    assert "_carReducedMotion()" in start and "_carFaceLive(false)" in start
    assert "_carFaceLive(true)" in function_body(home, "_carStop")
    assert "prefers-reduced-motion: reduce" in function_body(home, "_carReducedMotion")


def test_keys_on_a_button_inside_a_keyboard_card_stay_the_buttons():
    """The Opus read of row 1041: Enter on "Analyse" inside a Markets card ran the card's chart instead, because the
    keydown walk reached the card. Each inner button stops the walk on its own keys, and its own click then runs."""
    markets = read_static("app-markets.js")
    assert markets.count('data-on-key="Enter Space" data-on-keydown="ooStop(event)"') == 2


def test_the_markets_configure_heading_is_a_real_button_that_says_whether_it_is_open():
    html = read_static("index.html")
    assert '<button type="button" id="mkt-config-toggle" aria-expanded="false" aria-controls="mkt-config"' in html
    assert 'tg.setAttribute("aria-expanded", String(open))' in function_body(read_static("app-markets.js"), "toggleMktConfig")


def test_dialogs_filled_after_opening_have_a_name_when_they_open():
    assert '$("lv-title").textContent = t("Loading…");' in read_static("app-living.js")
    assert read_static("app-analysis.js").count('$("pc-title").textContent = t("Loading…");') == 2


def test_the_carousel_does_not_restart_under_keyboard_focus():
    home = read_static("app-home.js")
    assert "car.contains(document.activeElement)" in function_body(home, "_carRelease")
    assert "b.hidden = _carReducedMotion()" in function_body(home, "_carLabels")


def test_the_activity_label_takes_what_the_fixed_host_leaves():
    # R1076 (rows 1128/1129) replaced "the host gives way": the host keeps its 160 px slot (invariant #3), the label takes the
    # rest of the 300 px chip and ellipsizes, and the chip's hover carries the whole label and host (row 1131).
    css = read_static("app.css")
    assert ".activity { width:300px; box-sizing:border-box; position:relative; }" in css
    assert "#activity-label { flex:1 1 auto; min-width:0; overflow:hidden; text-overflow:ellipsis; }" in css
    assert ".activity .act-host { flex:0 0 160px; width:160px; min-width:160px;" in css
    assert ".activity .act-host:empty { visibility:hidden; }" in css
