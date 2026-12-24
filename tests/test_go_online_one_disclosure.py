"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Invariant #14g: every way of going online shows the ONE network disclosure (each lane and its hosts, the transport, the local
addresses, both caveats) before the click. The first-launch guide's "Go online & start collecting" went online at once under a
shorter text of its own, without the hosts: the first consent a reader gave was the least informed one.

The behaviour is driven in ``net_disclosure_node_test.js``. These tests keep a NEW way of going online from skipping it: they
count the ways, on the server and on the page, and each one must go through ``ensureOnline``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_helper import function_body, function_source, strip_comments

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"
#: The routes that take the app out of airplane mode, found below from the server's own source.
_GO_ONLINE_ROUTES = {"/network": "_postGoOnline", "/unattended/start": "unattendedStart"}


def _scripts() -> dict[str, str]:
    """Every page script and page, without whole-line comments; vendored code is not the app's."""
    out = {}
    for p in sorted([*_STATIC.rglob("*.js"), *_STATIC.rglob("*.html")]):
        rel = p.relative_to(_STATIC).as_posix()
        if "vendor/" not in rel:
            out[rel] = strip_comments(p.read_text(encoding="utf-8"))
    return out


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_the_popup_opens_unless_the_callers_screen_really_shows_the_list():
    proc = subprocess.run(["node", str(_ROOT / "tests" / "net_disclosure_node_test.js")], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_only_the_known_server_routes_go_online():
    found = {}
    for p in sorted((_ROOT / "src").rglob("*.py")):
        src = p.read_text(encoding="utf-8")
        if p.relative_to(_ROOT).as_posix() == "src/ingest/__init__.py":
            continue   # the definition itself
        for m in re.finditer(r"^\s*(?:\w+\.)*clear_kill_switch\(\)", src, re.M):
            routes = re.findall(r'^@router\.\w+\("([^"]+)"', src[: m.start()], re.M)
            found.setdefault(p.relative_to(_ROOT).as_posix(), []).append(routes[-1] if routes else "?")
    assert found == {"src/api/system.py": sorted(_GO_ONLINE_ROUTES)}, (
        f"a new way of going online: {found}. Its page action must await ensureOnline (invariant #14g), then name it here."
    )


def test_every_page_action_that_goes_online_asks_first():
    posts = []
    for rel, js in _scripts().items():
        assert "skipDialog" not in js, f"{rel}: a caller cannot switch the disclosure off"
        for m in re.finditer(r"/api/system(/network|/unattended/start)\b", js):
            call = js[m.start(): m.start() + 200]
            if re.search(r"""method["']?\s*:\s*["'](?:POST|PUT)""", call) and not re.search(r"online\s*:\s*false", call):
                posts.append((rel, m.group(1)))
    assert sorted(posts) == [("app-core.js", "/network"), ("app-diagnostics.js", "/unattended/start")], posts
    core = (_STATIC / "app-core.js").read_text(encoding="utf-8")
    assert '"/api/system/network", {method:"POST", body: JSON.stringify({online:true})}' in function_body(core, "_postGoOnline")
    # The one POST has one caller, the consent step; and that step has one caller, the gate that fails closed.
    code = "\n".join(_scripts().values())
    assert len(re.findall(r"\b_postGoOnline\(", code)) == 1 + strip_comments(function_body(core, "_ensureOnlineAsk")).count("_postGoOnline(")
    assert len(re.findall(r"\b_ensureOnlineAsk\(", code)) == 2, "the consent step is called by ensureOnline only"
    unattended = strip_comments(function_body((_STATIC / "app-diagnostics.js").read_text(encoding="utf-8"), "unattendedStart"))
    assert unattended.index("await ensureOnline(") < unattended.index("/api/system/unattended/start")


def test_the_consent_step_goes_online_from_two_places_only():
    ask = strip_comments(function_body((_STATIC / "app-core.js").read_text(encoding="utf-8"), "_ensureOnlineAsk"))
    assert ask.count("_postGoOnline(") == 2
    assert "if (opts.shownIn && _netDisclosureShown(opts.shownIn)) return _postGoOnline();" in ask
    assert "ok.onclick = async () => done(await _postGoOnline());" in ask
    assert ask.index("_netDisclose(") < ask.index("ok.onclick = async"), "the popup draws the list before its button works"


def test_there_is_one_disclosure_and_the_guide_borrows_it():
    html = (_STATIC / "index.html").read_text(encoding="utf-8")
    for one in ('id="net-disclosure"', 'id="net-consent-lanes"', 'id="net-consent-ifaces"', "Where this will let the app connect:",
                "public address your ISP or VPN presents", "Airplane mode here controls only this app's network"):
        assert html.count(one) == 1, f"{one}: a second copy of the disclosure can drift from the first"
    guide = html.split('id="guide-wizard"', 1)[1].split("</dialog>", 1)[0]
    assert '<div id="gw-disclosure"></div>' in guide
    assert 'id="gw-go-online" disabled' in guide, "the button waits for the list"
    core = (_STATIC / "app-core.js").read_text(encoding="utf-8")
    assert '_netDisclose($("gw-disclosure"), $("gw-go-online")' in function_source(core, "_gwRenderFinish")
    callers = [rel for rel, js in _scripts().items() for _ in re.finditer(r"\bshownIn\s*:", js)]
    assert callers == ["app-core.js"], callers
    assert '{ shownIn: $("gw-disclosure") }' in core
