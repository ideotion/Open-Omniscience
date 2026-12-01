"""ooLive: text drawn in the active language that follows a language switch (row 364).

The behaviour is driven as real code in ``oo_live_node_test.js`` (draw, repaint, release back to
the walker, a gone node pruned, a foreign write dropped, one throwing render isolated); this file
is its driver, plus the wiring a rename would break silently: the one ``oo:langchange`` listener
calls ``ooLiveRepaint`` behind a ``typeof`` guard, and the helper is declared once.
"""

from __future__ import annotations

import pathlib
import re
import subprocess

from tests.js_source_helper import function_body, strip_comments

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_STATIC = _ROOT / "src" / "static"


def test_oolive_in_node():
    proc = subprocess.run(
        ["node", str(_ROOT / "tests" / "oo_live_node_test.js")],  # noqa: S607
        capture_output=True,
        text=True, encoding="utf-8",
        check=False,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "oo_live_node_test.js: OK" in proc.stdout


def test_the_listener_repaints_and_the_helper_is_declared_once():
    boot = (_STATIC / "app-boot.js").read_text(encoding="utf-8")
    assert 'typeof ooLiveRepaint === "function") ooLiveRepaint();' in boot
    every = "".join(p.read_text(encoding="utf-8") for p in sorted(_STATIC.glob("*.js")))
    for name in (
        "ooLive",
        "ooLiveHtml",
        "ooLiveRepaint",
        "_ooLiveTake",
        "_ooLiveDraw",
        "_ooLiveDrop",
        "_ooLiveMark",
        "_ooLiveForeign",
        "_ooLiveWatch",
    ):
        found = re.findall(rf"(?<![\w$.])function\s+{name}\s*\(", every)
        assert len(found) == 1, (
            f"{name} declared {len(found)} times: a later one silently overrides"
        )


def test_a_root_walk_keeps_the_records_the_walker_has_not_seen():
    """``apply(root)`` disconnects the walker's observer, which drops its queued records; a root walk from
    ooLiveHtml letting a host go must not lose a change made elsewhere in the same task, so they are taken first."""
    body = function_body((_STATIC / "i18n.js").read_text(encoding="utf-8"), "apply")
    assert "observer.takeRecords().length) schedule();" in body
    assert body.index("takeRecords") < body.index("observer.disconnect()")


def test_a_text_render_has_no_path_to_innerhtml():
    """ooLive keeps a text render apart from an HTML one, under its own name and on its own path, so what a text
    render returns can only reach textContent. With one shared ``render`` field the HTML write sat on the same path,
    and a static reader (CodeQL on PR #2329) traced a form value drawn through ooLive into innerHTML."""
    core = (_STATIC / "app-core.js").read_text(encoding="utf-8")
    assert "function ooLive(el, render) { _ooLiveTake(el, render, null); }" in core
    assert "function ooLiveHtml(el, render) { _ooLiveTake(el, null, render); }" in core
    draw = strip_comments(function_body(core, "_ooLiveDraw"))
    # ONE innerHTML write, on the markup branch: it sits after s.markup() and before the text branch begins.
    assert draw.count("innerHTML") == 1, "the text branch must never write HTML"
    assert draw.index("s.markup()") < draw.index("el.innerHTML = ") < draw.index("s.text()")
    assert "s.span.textContent = " in draw
    assert "s.render" not in draw
