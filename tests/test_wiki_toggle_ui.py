"""The Wikipedia-stream toggle: its markup, its wiring, and its node driver.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Q702's NOTE (ruled 2026-09-15): "make it default on, and add a toggle on the taskbar
-like the AI toggle, with a nice and consistent animation- , to allow users to stop /
start / halt / resume wikipedia streaming". The label of Q702's answer said "default
off"; the note inverts it, and the beta pathway's working mode states that where the
two disagree the note is the ruling.

WHAT IS ASSERTED HERE AND WHAT IS NOT. Source-level assertions can only prove that a
thing EXISTS, never that it works -- the recorded lesson is a substring check that
stayed green against a mutant reading a field and discarding it. So the BEHAVIOUR is
driven in ``tests/wiki_toggle_node_test.js``, which extracts the shipped painter and
executes it; this file pins the structural facts a node harness cannot see (that the
button is in the chrome, that it carries the opt-out marker, that the CSS exists, that
boot calls the loader) and runs that driver.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.js_source_helper import (
    array_literal,
    css_rule,
    event_listener_bodies,
    function_body,
    function_source,
    strip_comments,
)

_ROOT = Path(__file__).resolve().parents[1]
_INDEX = _ROOT / "src" / "static" / "index.html"
_SOURCES = _ROOT / "src" / "static" / "app-sources.js"
_BOOT = _ROOT / "src" / "static" / "app-boot.js"
_CORE = _ROOT / "src" / "static" / "app-core.js"
_CSS = _ROOT / "src" / "static" / "app.css"

_STATES = ("running", "halted", "stopped")

#: The hosts the lane's consent line must name, as WHOLE TOKENS, in every locale.
#: A frozenset rather than two literals at the assertion site: the check below is a
#: set difference, which says "these must all be present" in one expression and keeps
#: the host strings out of an `in` comparison -- the shape CodeQL reads as an
#: incomplete URL substring check whatever the right-hand side actually is.
_EXPECTED_HOSTS = frozenset({"stream.wikimedia.org", "wikimedia.org"})


def _button() -> str:
    """The toggle's own markup. One slice, bounded by the element's own close tag.

    Kept local because the shared helper has no HTML-element slicer; it is a single
    literal-bounded span rather than one of the brace-matching shapes that module
    exists to stop being re-derived.
    """
    html = _INDEX.read_text(encoding="utf-8")
    at = html.find('<button class="icon-btn" id="wiki-toggle"')
    assert at != -1, "#wiki-toggle is not in index.html"
    return html[at : html.index("</button>", at)]


#: Every function that renders a string on this surface. Named, because a guard that
#: reads one of them and calls itself complete is the blind spot it was written to
#: close -- and because a new function added here has to be added to this tuple, which
#: is a visible act rather than a silent omission.
_TOGGLE_FUNCTIONS = ("_paintWikiLane", "loadWikiLane", "toggleWikiLane", "stopWikiLane")


def _rendered_strings() -> set[str]:
    """Every literal this surface passes through ``t9()``, plus its markup's own."""
    src = _SOURCES.read_text(encoding="utf-8")
    out: set[str] = set()
    for name in _TOGGLE_FUNCTIONS:
        out |= set(re.findall(r't9\(\s*"((?:[^"\\]|\\.)*)"', function_source(src, name)))
    out |= set(re.findall(r'(?:title|aria-label)="([^"]+)"', _button()))
    return out


def test_the_toggle_lives_in_the_TOP_BAR_beside_the_other_two_chrome_toggles():
    """Q702's NOTE says "on the taskbar". Its neighbours are what make that true."""
    html = _INDEX.read_text(encoding="utf-8")
    wiki = html.index('id="wiki-toggle"')
    net = html.index('id="net-toggle"')
    rate = html.index('id="rate-toggle"')
    header_end = html.index("</header>")
    assert wiki < header_end, "the toggle must be inside the chrome header"
    assert rate < wiki < net, (
        "the toggle left the run of chrome icon buttons; invariant #3's constant "
        "footprint is about THAT strip"
    )


def test_the_button_carries_the_i18n_walker_OPT_OUT():
    """``data-i18n-dyn``: its title is ALREADY translated by the painter.

    Without it the DOM walker caches the first-seen text as "the original English" --
    the poisoning half of the frozen-locale bug, which then survives every switch.
    """
    assert "data-i18n-dyn" in _button()


def test_the_glyph_is_ONE_constant_mark_whose_FILL_is_the_state():
    """Invariant #14's grammar: never an action glyph that swaps on click."""
    button = _button()
    # The W itself is everything before the state pip (a corner indicator that describes
    # the state and is never an action glyph -- see test_the_state_pip_*).
    glyph = button[: button.index('id="wiki-pip"')]
    assert glyph.count("<path") == 1, (
        "more than one path in the glyph -- the state must be the FILL of one constant "
        "mark, not a different picture per state"
    )
    assert 'id="wiki-mark"' in glyph
    painter = _painter_body()
    assert 'setAttribute("fill"' in painter, "the painter does not set the FILL"


def _painter_body() -> str:
    """Through the shared slicer, never a local brace walk.

    ``tests/js_source_helper`` exists because that walk was re-derived in dozens of
    files and got the default-parameter case wrong each time; ``test_source_slicing_
    discipline`` counts every re-derivation and its budget has zero slack.
    """
    return function_source(_SOURCES.read_text(encoding="utf-8"), "_paintWikiLane")


def test_the_painter_handles_every_state_the_backend_can_store():
    """A state the painter cannot draw is a control that lies about the lane."""
    from src.scheduler.settings import WIKI_LANE_STATES

    assert set(WIKI_LANE_STATES) == set(_STATES), (
        "the backend's state vocabulary moved; this test and the painter are its readers"
    )
    # Through the shared slicer: a local regex over an array literal is exactly the
    # re-derivation ``tests/js_source_helper`` exists to end, and its budget counts one.
    declared = array_literal(_SOURCES.read_text(encoding="utf-8"), "WIKI_LANE_STATES")
    drawn = set(re.findall(r'"([a-z]+)"', declared))
    assert drawn == set(WIKI_LANE_STATES), (
        f"the UI draws {sorted(drawn)} and the backend stores {sorted(WIKI_LANE_STATES)}; "
        "a state the painter does not know would be drawn as whatever the else-branch is"
    )


def test_going_to_RUNNING_passes_the_ONE_consent_popup():
    """Invariant #14: every offline -> online transition passes ``ensureOnline``.

    Starting the stream opens a connection to stream.wikimedia.org, so it is a
    transition. The settings write itself is loopback and needs no gate; the EGRESS
    does. Scoped to the toggle's own function body, never a whole-file search -- a
    "must be present" guard is only as strong as the scope it searches.
    """
    # Strip comments first: a guard that reads un-stripped source cannot tell a call
    # from a note ABOUT a call -- the recorded defect where a "must be present" guard
    # stayed green after the call was commented out.
    code = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "toggleWikiLane"))
    assert "ensureOnline(" in code, "the start path does not pass the consent popup"
    assert 'next === "running"' in code, (
        "the gate is not conditional on the direction; gating a PAUSE on a network "
        "consent popup would ask for permission to stop using the network"
    )


def test_the_consent_popup_is_told_WHICH_lane_this_action_turns_on():
    """Delegated click-through 2026-09-26, row P: "Start the Wikipedia stream" headed a
    popup that listed the Wikipedia lane under "Switched off right now" -- the state the
    click was about to end. The toggle names the lane it enables; ``_laneState`` sorts
    it as on (driven in ``net_lane_state_node_test.js``)."""
    code = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "toggleWikiLane"))
    assert re.search(r'ensureOnline\(\s*\w+\s*,\s*\{\s*enabling:\s*"wikipedia"\s*\}\s*\)', code), (
        "the start path no longer tells the popup which lane it turns on"
    )


def test_the_toasts_CONFIRM_a_state_rather_than_repeat_an_order():
    """Row P again: after a pause the toast read "Pause the Wikipedia stream", the
    button's own action label, which reads as an instruction. A toast confirms what
    happened, in the hover's heading for the state the server returned."""
    src = _SOURCES.read_text(encoding="utf-8")
    for name in ("toggleWikiLane", "stopWikiLane"):
        code = strip_comments(function_body(src, name))
        toasts = code[code.index("toast("):]
        for order in ("Pause the Wikipedia stream", "Stop the Wikipedia stream",
                      "Resume the Wikipedia stream", "Start the Wikipedia stream"):
            assert f't9("{order}")' not in toasts, f"{name} toasts the order {order!r}"
        # toggleWikiLane names the state through _wikiLaneHeading AFTER re-reading the status
        # (whose paused words are that function's own); stopWikiLane names it directly.
        assert ('t9("Wikipedia stream: paused")' in toasts
                or "toast(_wikiLaneHeading(" in toasts), f"{name} no longer confirms a state"


def test_stopping_and_pausing_are_NOT_gated_on_a_network_consent():
    """Turning something off must never require consent to go online."""
    body = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "stopWikiLane"))
    assert "ensureOnline" not in body


def test_boot_loads_the_real_state_rather_than_trusting_the_markup():
    assert "loadWikiLane()" in _BOOT.read_text(encoding="utf-8")


def test_a_language_switch_REPAINTS_the_toggle_from_the_state_it_already_holds():
    """The frozen-locale class. And it must NEVER fetch: a switch is not a refresh."""
    # EVERY listener body, never the first one: an anchor to "the first occurrence" is
    # an unstated uniqueness assumption, and adding a second listener earlier in module
    # order once broke three guards at once, each accusing the wrong code.
    bodies = event_listener_bodies(_BOOT.read_text(encoding="utf-8"), "oo:langchange")
    assert bodies, "no oo:langchange listener at all in app-boot.js"
    # Matched on the CALL and its first argument, not on an exact argument list: the
    # guard is about "something repaints it from state it already holds", and pinning
    # the arity would redden on a correct change (the recorded proxy-assertion trap).
    assert any(re.search(r"_paintWikiLane\(\s*_wikiLaneState\b", b) for b in bodies), (
        f"none of the {len(bodies)} langchange handler(s) repaints the toggle; its "
        "hover would stay frozen in whichever locale painted it first"
    )


def test_the_LIVE_state_has_an_accent_that_is_theme_derived_and_reduced_motion_safe():
    """The note asks for "a nice and consistent animation"; the repo's rule is that a
    colour comes from a token via ``color-mix``, never a hardcoded hue."""
    css = _CSS.read_text(encoding="utf-8")
    # Brace-matched to the rule itself: a fixed span once read 820 lines instead of 20,
    # inside which the token it was looking for appeared 73 times.
    block = css_rule(css, "#wiki-toggle.wiki-live")
    assert "color-mix" in block and "var(--accent)" in block
    assert not re.search(r"#[0-9a-fA-F]{3,6}\b", block), (
        "a hardcoded hue in the toggle's accent -- it must be derived from the theme's "
        "tokens so all 17 themes work"
    )
    assert "prefers-reduced-motion" in css[css.index("#wiki-toggle.wiki-live") :], (
        "the breathing ring has no reduced-motion escape; the static accent and the "
        "glyph FILL still carry the state, so disabling it costs nothing"
    )


def test_every_sentence_the_toggle_renders_is_KEYED_IN_ALL_TWELVE_LOCALES():
    """The informed-consent non-negotiable: a caveat surface ships x12.

    The three i18n gates measure the locale FILES; this measures the other direction --
    that every literal this specific surface renders has a key everywhere. A string
    that never requests a key is missing none, which is how English reaches eleven
    locales with every gate green.
    """
    # EVERY function this surface owns, not just the painter. Extracting only the
    # painter is how "Stop the Wikipedia stream" -- rendered by `stopWikiLane`'s toast
    # and by nothing else -- reached the locale merge unkeyed while this guard read
    # green. A surface's strings are wherever the surface says them.
    rendered = _rendered_strings()
    assert rendered, "nothing extracted -- this guard would pass against anything"
    locales = sorted((_ROOT / "src" / "static" / "locales").glob("*.json"))
    assert len(locales) == 12, f"expected twelve locale files, found {len(locales)}"
    for path in locales:
        catalogue = json.loads(path.read_text(encoding="utf-8"))
        missing = sorted(s for s in rendered if s not in catalogue)
        assert not missing, f"{path.name} is missing {len(missing)}: {missing[:3]}"


def test_the_host_names_survive_every_translation_verbatim():
    """A localized hostname is an unreachable address printed on a consent surface."""
    key = (
        "This lane contacts stream.wikimedia.org, each edition's Action API, "
        "and wikimedia.org for daily pageviews."
    )
    for path in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        value = json.loads(path.read_text(encoding="utf-8")).get(key)
        assert value, f"{path.name} has no translation for the hosts line"
        # WHOLE TOKENS, not substrings. `"...stream.wikimedia.org...".find("wikimedia.org")`
        # succeeds, so a substring check for the pageviews host was being satisfied by the
        # STREAM host and testing nothing -- a translation that dropped the second host
        # entirely would have passed. (CodeQL flagged the same shape in this slice's node
        # test; the weak assertion underneath it was the defect worth fixing, in both
        # languages.)
        # Trailing `-`/`.` trimmed: a host token cannot end in one, and Bengali
        # attaches its genitive suffix to a Latin word with a hyphen
        # (`stream.wikimedia.org-এর`, the same shape bn.json already uses for `GB-কে`),
        # so a greedy class would report a mangled host where the host is verbatim.
        hosts = {h.rstrip("-.") for h in re.findall(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value)}
        # A SET DIFFERENCE, not two membership tests. Python spells substring
        # containment and set membership with the SAME operator, so a host literal on
        # the left of `in` is indistinguishable to a reader -- and to CodeQL, which
        # flagged exactly that as incomplete URL substring sanitization even after the
        # value on the right had become a set of whole tokens. Taking the difference
        # states the property directly, is not the shape the query looks for, and
        # reports BOTH missing hosts at once instead of stopping at the first.
        missing = _EXPECTED_HOSTS - hosts
        assert not missing, (
            f"{path.name} does not carry {sorted(missing)} as whole tokens; it has "
            f"{sorted(hosts)}. A localised or mangled hostname is an unreachable "
            "address printed on a consent surface."
        )


@pytest.mark.skipif(
    subprocess.run(["which", "node"], capture_output=True).returncode != 0,
    reason="node is not installed",
)
def test_the_node_driver_runs_the_real_painter():
    """The behavioural half. Registered here so the every-node-suite-has-a-driver
    guard can see it -- a node suite nothing runs is a file, not a test."""
    proc = subprocess.run(
        ["node", str(_ROOT / "tests" / "wiki_toggle_node_test.js")],
        capture_output=True,
        text=True, encoding="utf-8",
    )
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_the_toggle_reads_the_STATUS_not_only_the_config():
    """The config holds the operator's CHOICE; the status holds the choice AND
    whether anything is acting on it. Reading only the first is what would let this
    button claim a stream that is not running."""
    code = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "loadWikiLane"))
    assert "/api/scheduler/status" in code
    assert "wiki_lane" in code


def test_a_CHOSEN_but_idle_lane_is_not_drawn_as_a_running_one():
    """A control that renders claims its capability. Nothing consumes
    ``wiki_lane_state`` on this build, so "running" is a choice and not an event, and
    the surface has to say which."""
    body = _painter_body()
    assert "_wikiLaneActive" in body, "the painter never reads whether anything is collecting"
    assert 'classList.toggle("wiki-live", running && _wikiLaneActive)' in body, (
        "the LIVE accent is gated on the choice rather than on the activity; a "
        "breathing ring over an idle lane is the picture contradicting the words"
    )


def test_the_backend_reports_the_two_facts_SEPARATELY():
    from src.api.scheduler import _wiki_lane_block

    block = _wiki_lane_block()
    assert set(block) >= {"state", "active", "reason", "states"}
    assert block["active"] is False, (
        "something now consumes wiki_lane_state -- good, but this block and the UI "
        "sentence that depends on it both have to learn about it"
    )
    # Was ``no-collector-yet`` while nothing in this tree constructed a stream. A
    # collector exists now (``src/wiki/service.py``), so the honest reasons are the
    # two MEASURED ones: our own airplane mode, or a lane nobody has started.
    assert block["reason"] in ("not-started", "airplane-mode"), block["reason"]
    banned = ("score", "ranking", "rating", "grade")
    for key in block:
        assert not any(b in key.lower() for b in banned), key


def test_the_reason_travels_as_a_TOKEN_never_as_prose():
    """A payload field that is prose renders untranslated English to every non-English
    operator; the sentence is composed by the UI through ``OOI18N.t`` and ships x12."""
    from src.api.scheduler import _wiki_lane_block

    reason = _wiki_lane_block()["reason"]
    assert " " not in reason and reason.islower(), f"{reason!r} reads as prose, not a token"


def test_OUR_OWN_airplane_mode_is_named_as_ours_and_not_as_the_lane_being_unbuilt():
    """Invariant #14e's corollary: a refusal BY THE KILL SWITCH is named as such
    wherever it can surface. An operator told the feature is unbuilt, while their own
    setting is what is holding it, has been sent to look in the wrong place."""
    from src.api.scheduler import _wiki_lane_reason
    from src.ingest import activate_kill_switch, clear_kill_switch

    assert _wiki_lane_reason("running", False) == "not-started"
    activate_kill_switch()
    try:
        assert _wiki_lane_reason("running", False) == "airplane-mode"
    finally:
        clear_kill_switch()
    assert _wiki_lane_reason("running", True) is None, "a live stream needs no excuse"
    assert _wiki_lane_reason("halted", False) is None, (
        "the state is its own explanation; a second one beside it is noise"
    )


def test_the_lane_block_carries_the_operators_own_choices_and_a_MEASURED_budget():
    from src.api.scheduler import _wiki_lane_block

    block = _wiki_lane_block()
    assert len(block["editions"]) == 12, "Q725 = a's 'default: all twelve'"
    assert block["budget_gb"] == 150, "R53's published default (Q707's 20, raised)"
    assert block["wizard_done"] is False, "nobody has been through it in a fresh install"
    assert "method" in block["budget"] or "reason" in block["budget"], (
        "every figure carries how it was obtained, or why there is none"
    )


def test_ACTIVE_is_measured_from_the_running_loop_not_hardcoded():
    """The inverse lie this avoids.

    ``active: False`` as a constant is true today and becomes a LIE the day someone
    wires a collector and does not think to come back here -- an operator told nothing
    is happening while their machine streams, which is the worse direction of the two.
    ``live_streams()`` is maintained by the read loop itself, so the answer is true in
    both directions without anyone remembering anything.
    """
    from src.api.scheduler import _wiki_lane_block
    from src.wiki import stream as stream_mod

    assert _wiki_lane_block()["active"] is False, "nothing is running, so nothing claims to be"

    # A stream inside its loop registers itself; the block sees it WITHOUT any other
    # change. Driven through the real registry rather than by patching the block.
    fake = object()
    with stream_mod._LIVE_LOCK:
        stream_mod._LIVE[id(fake)] = ("en", "fr")
    try:
        block = _wiki_lane_block()
        assert block["active"] is True, (
            "a running stream did not reach the status; `active` is not measured"
        )
        assert block["reason"] is None, "there is nothing to explain while it runs"
        assert block["editions_live"] == ["en", "fr"]
    finally:
        with stream_mod._LIVE_LOCK:
            stream_mod._LIVE.pop(id(fake), None)
    assert _wiki_lane_block()["active"] is False, "the registry did not clear"


def test_a_real_run_registers_and_DEREGISTERS_itself():
    """Through the actual client, so the registry is not a second thing to remember."""
    from src.testing.wiki_stream_fixture import FixtureStreamSession
    from src.wiki.stream import WikiEventStream, live_streams

    # Sampled from INSIDE the loop, because the registry is only interesting while
    # the run is in flight: a check after it returns can only ever see the empty
    # registry, and would pass against a version that never registered at all. (The
    # recorded rule that a test for "this is asynchronous" must observe DURING.)
    seen: list[int] = []

    def sample(*_args):
        seen.append(len(live_streams()))

    stream = WikiEventStream(session=FixtureStreamSession(), editions=("oo",))
    stream.run(lambda _change: None, max_connections=1, on_position=sample)
    assert seen, "the fixture delivered nothing, so the registry was never observed"
    assert max(seen) == 1, "the run did not register itself while it was running"
    assert live_streams() == (), "the run did not deregister itself when it ended"


def test_a_run_that_RAISES_still_deregisters():
    """A registry that leaks on the error path would report a dead stream as live."""
    import pytest as _pytest

    from src.ingest import activate_kill_switch, clear_kill_switch
    from src.testing.wiki_stream_fixture import FixtureStreamSession
    from src.wiki.stream import StreamStopped, WikiEventStream, live_streams

    stream = WikiEventStream(session=FixtureStreamSession(), editions=("oo",))
    activate_kill_switch()
    try:
        with _pytest.raises(StreamStopped):
            stream.run(lambda _c: None, max_connections=1)
    finally:
        clear_kill_switch()
    assert live_streams() == (), "a refused run stayed in the registry as though live"


def test_the_state_pip_draws_five_states_by_SHAPE_and_never_a_play_or_pause_glyph():
    """The top-bar W was unreadable: a stream that was only CHOSEN drew the same filled W
    as one that was arriving, and paused looked like stopped. The pip in the corner says
    which, by shape (a colour alone fails for anyone who cannot tell the hues apart)."""
    html = _INDEX.read_text(encoding="utf-8")
    css = _CSS.read_text(encoding="utf-8")
    pip = html[html.index('id="wiki-pip"') :]
    pip = pip[: pip.index("</span>")]
    assert 'aria-hidden="true"' in pip[:80], "the pip repeats the hover; a screen reader reads the button"
    for shape in ("pip-dot", "pip-ring", "pip-dash", "pip-x"):
        assert f'class="{shape}"' in pip, shape
    assert "pip-bars" not in pip and "pip-play" not in pip, (
        "invariant #14: never a play or pause glyph -- the pip describes the state, "
        "not the action a click performs"
    )
    for state in ("live", "held", "waiting", "paused", "stopped"):
        assert f'#wiki-toggle[data-wiki="{state}"]' in css, f"no CSS for the {state} pip"
    # The pip sits in the corner, out of flow: the button's footprint is invariant #3.
    rule = css_rule(css, "#wiki-pip")
    assert "position:absolute" in rule.replace(" ", ""), "the pip must not change the button's size"
    assert "data-wiki" in _painter_body(), "the painter never sets data-wiki"


def test_a_click_on_a_HELD_stream_starts_it_rather_than_pausing_something_not_running():
    """'Nothing happens' on click: a stream chosen but held (airplane mode, or not started
    in this session) was PAUSED by the click -- the opposite of the intent, and a change
    too faint to see. Held -> running (through the one consent popup); live -> paused."""
    body = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "toggleWikiLane"))
    assert "_wikiLaneHeld(" in body, "toggleWikiLane does not tell a held stream from a live one"
    assert re.search(r'next\s*=\s*\(from === "running" && !held\)\s*\?\s*"halted"\s*:\s*"running"', body)


def test_the_toggle_repaints_when_the_network_crosses_and_when_a_switch_is_saved():
    """The 'reactive' complaint: going online started the stream and the W kept saying
    'chosen, not connected' until the next minute's poll; ticking the walk's box changed
    nothing on the bar."""
    core = strip_comments(function_body(_CORE.read_text(encoding="utf-8"), "_paintNetwork"))
    assert "_wikiLaneRefreshSoon()" in core, "a network crossing does not re-read the stream's status"
    walk = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "saveWikiWalk"))
    assert "loadWikiLane()" in walk and "loadWikiLaneSummary()" in walk


def test_the_toast_after_a_click_names_what_the_STATUS_then_says_not_what_was_asked():
    """A held stream whose start fails (or has not connected yet) was toasted 'running':
    a state the app did not have. The toast follows a re-read and names the real one."""
    body = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "toggleWikiLane"))
    assert "await loadWikiLane()" in body
    assert "toast(_wikiLaneHeading(" in body
    assert 'toast(now === "running"' not in body, "the toast claims the state that was asked for"


def test_airplane_mode_outranks_a_stream_the_server_still_lists_as_live():
    """A stopping stream stays registered until its blocking read returns, so the status can
    say active:true for up to a minute after airplane mode is engaged. The server's own
    ``online`` decides: live under airplane mode is a claim the app does not have."""
    body = strip_comments(function_body(_SOURCES.read_text(encoding="utf-8"), "loadWikiLane"))
    assert "st.online === false" in body
    assert "!offline && lane.active === true" in body


def test_the_network_crossing_hook_has_its_own_memory_and_the_offline_POST_rereads():
    core = strip_comments(function_body(_CORE.read_text(encoding="utf-8"), "_paintNetwork"))
    assert "_wikiNetSeen" in core and "_was ===" not in core.split("_wikiNetSeen")[0][-200:], (
        "the crossing must be judged against the last PAINT, not _netOnline (which the poll "
        "writes without painting and which starts at true, so boot counted as a crossing)"
    )
    toggle = strip_comments(function_body(_CORE.read_text(encoding="utf-8"), "toggleNetwork"))
    assert "_wikiLaneRefreshSoon()" in toggle, "the offline POST never re-reads the toggle"
