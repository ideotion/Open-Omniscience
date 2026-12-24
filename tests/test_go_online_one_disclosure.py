"""
Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

Invariant #14g: every way of going online shows the ONE network disclosure (each lane and its hosts, the transport, the local
addresses, both caveats) before the click. The first-launch guide's "Go online & start collecting" went online at once under a
shorter text of its own, without the hosts: the first consent a reader gave was the least informed one.

The behaviour is driven in ``net_disclosure_node_test.js``. The two tables below keep a NEW way of going online from skipping
it: they name every function of the server that clears the kill switch (or calls one that does) and every page function that
names one of the routes that go online, and a site that is not in its table fails. LIMITS, stated: a page script that builds
such an address from pieces, or a server call made under a name that never mentions the functions below, is not seen here.
"""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_source_helper import function_body, function_source, strip_comments

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"
#: Everything on the server that opens the network, by the function it sits in.
_SERVER = {
    ("src/api/system.py", "set_network_mode"), ("src/api/system.py", "unattended_start"),
    ("src/api/system.py", "set_network_mode_route"),   # row 1337: the same address, which hands on to set_network_mode
    ("src/api/system.py", "go_online_unless_stopped_since"),   # row 1410: the release run, refused once airplane mode was asked for
    ("src/api/scheduler.py", "_start_opening_the_network"), ("src/api/scheduler.py", "scheduler_start"),
    ("src/api/scheduler.py", "scheduler_run_now"), ("src/monitoring/release_run.py", "_arm_soak"),
}
_OPENERS = re.compile(r"clear_kill_switch\w*|_start_opening_the_network|set_network_mode|unattended_start|go_online_unless_stopped_since")
#: The addresses that reach them, and the AI-install window's (a question of its own, airplane mode stays on).
_ADDRESS = re.compile(r"/api/(?:(system/network|system/unattended/start|scheduler/start|scheduler/run-now|system/egress-window)"
                      r"|diagnostics/(release-run(?:/resume)?))(?![\w/-])")
#: Every page function that names one. "asks": awaits ensureOnline and stops on anything but a yes. "step": inside the consent
#: step itself. "reads" / "goes offline": opens nothing, which its test below checks from the call's own options. "names": a table
#: or a comparison of addresses, never a call (row 1337: oo-token.js looks at the requests the pages send).
_PAGE = {
    ("app-backup.js", "firstRun", "scheduler/run-now"): "asks",
    ("app-backup.js", "panicWipe", "system/network"): "reads",
    ("app-sources.js", "schedulerStart", "scheduler/start"): "asks",
    ("app-sources.js", "schedulerRunNow", "scheduler/run-now"): "asks",
    ("app-diagnostics.js", "unattendedStart", "system/unattended/start"): "asks",
    ("app-diagnostics.js", "releaseRunStart", "release-run"): "asks",
    ("app-diagnostics.js", "releaseRunResume", "release-run/resume"): "asks",
    ("app-core.js", "_postGoOnline", "system/network"): "step",
    ("app-core.js", "_openEgressWindow", "system/egress-window"): "step",
    ("app-core.js", "toggleNetwork", "system/network"): "goes offline",
    ("app-core.js", "closeEgressWindow", "system/egress-window"): "goes offline",
    ("taskmanager.js", "wireAir", "system/network"): "goes offline",
    ("app-core.js", "_resolveNetState", "system/network"): "reads",
    ("app-core.js", "_ensureOnlineAsk", "system/network"): "reads",
    ("app-core.js", "_askFirstNetState", "system/network"): "reads",
    ("app-core.js", "_ensureAiEgressAsk", "system/network"): "reads",
    ("app-core.js", "_ensureAiEgressAsk", "system/egress-window"): "reads",
    ("app-core.js", "_startEgressPoll", "system/egress-window"): "reads",
    ("app-core.js", "initEgressWindow", "system/egress-window"): "reads",
    ("app-core.js", "_pollNetwork", "system/network"): "reads",
    ("simple/simple.js", "StatusPanel", "system/network"): "reads",
    ("simple/simple.js", "goOnline", "system/network"): "reads",
    ("taskmanager.js", "postResumeAll", "system/network"): "reads",
    ("taskmanager.js", "loadEgress", "system/egress-window"): "reads",
    **{("oo-token.js", "?", address): "names" for address in (
        "system/network", "system/unattended/start", "scheduler/start", "scheduler/run-now", "system/egress-window", "release-run",
        "release-run/resume")},
    ("oo-token.js", "wrap", "system/network"): "names",
}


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
    # The last line too: a promise that never settles ends node quietly, with exit code 0 and the rest of the file not run.
    assert proc.returncode == 0 and "net_disclosure_node_test.js: OK" in proc.stdout, proc.stdout + proc.stderr


def test_only_the_known_server_functions_open_the_network():
    found = set()
    for p in sorted((_ROOT / "src").rglob("*.py")):
        rel = p.relative_to(_ROOT).as_posix()
        text = p.read_text(encoding="utf-8")
        if rel == "src/ingest/__init__.py" or not _OPENERS.search(text):
            continue   # the definitions themselves
        def walk(node, inside, rel=rel):
            for child in ast.iter_child_nodes(node):
                here = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else inside
                names = [child.id] if isinstance(child, ast.Name) else [child.attr] if isinstance(child, ast.Attribute) else (
                    [a.name for a in child.names] if isinstance(child, ast.ImportFrom) else [])
                if any(_OPENERS.fullmatch(n) for n in names):
                    found.add((rel, here))
                walk(child, here)
        walk(ast.parse(text), None)
    assert found == _SERVER, (
        f"new: {sorted(found - _SERVER, key=str)}, gone: {sorted(_SERVER - found, key=str)}. A new way of going online needs a page "
        "action that awaits ensureOnline (invariant #14g); then name both here."
    )


def _page_sites() -> dict[tuple[str, str, str], list[str]]:
    sites: dict[tuple[str, str, str], list[str]] = {}
    for rel, js in _scripts().items():
        for m in _ADDRESS.finditer(js):
            if rel == "oo-token.js" and re.match(r"""["']: 1\b|["'] (?:&&|\?)""", js[m.end():]):
                continue   # it passes on what another script asks for: the address is a table's key or a comparison there, never a call
            names = re.findall(r"function (\w+)\s*\(", js[: m.start()])
            sites.setdefault((rel, names[-1] if names else "?", m.group(1) or m.group(2)), []).append(js[m.start(): m.start() + 170])
    return sites


def test_every_page_function_that_reaches_the_network_switch_is_known():
    sites = _page_sites()
    assert set(sites) == set(_PAGE), f"new: {sorted(set(sites) - set(_PAGE))}, gone: {sorted(set(_PAGE) - set(sites))}"
    for (rel, name, address), kind in _PAGE.items():
        for call in sites[(rel, name, address)]:
            sends = re.match(r"""[^"']*["'],\s*\{\s*method\s*:""", call)
            if kind == "names":
                assert re.match(r"""[^"']*["'](?:: 1\b| &&| \?)""", call), f"{rel} calls {address}: {call}"
            elif kind == "reads":
                assert re.match(r"""[^"']*["'](?:\)|, \{ ?(?:polled|ooNow): true ?\}\))""", call), f"{name} names {address} with options of its own: {call}"
            else:
                assert sends, f"{name}: the call's options are written where this test can read them: {call}"
                opens = re.search(r"(?:online|open)\s*:\s*true", call)
                assert not opens if kind == "goes offline" else True, call
                if kind == "goes offline":
                    assert re.search(r"(?:online|open)\s*:\s*false", call), call
        if kind == "asks":
            body = strip_comments(function_body((_STATIC / rel).read_text(encoding="utf-8"), name))
            asked = re.search(r"if \((?:typeof ensureOnline !== \"function\"\s*\|\| )?!await ensureOnline\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)\) return;", body)
            assert asked and asked.end() < body.index(address), f"{name} reaches {address} before the reader's yes"
            # Nothing slow sits between the answer and the request: airplane mode switched on in between would be undone by it.
            # firstRun, which no page calls, seeds and imports first.
            waits = re.findall(r"\bawait\b(?!\s+api\(\"/api/(?:diagnostics/)?$)", body[asked.end(): body.index(address)])
            assert name == "firstRun" or not waits, f"{name} waits for something after the reader's yes"


def test_the_consent_steps_are_reached_only_through_their_gates():
    code = "\n".join(_scripts().values())
    core = (_STATIC / "app-core.js").read_text(encoding="utf-8")
    assert "skipDialog" not in code, "a caller cannot switch the disclosure off"
    # Every mention counts, so an alias is a mention too: the definition, and the uses inside the one consent step.
    for name, user, uses in (("_postGoOnline", "_ensureOnlineAsk", 2), ("_openEgressWindow", "_ensureAiEgressAsk", 2),
                             ("_ensureOnlineAsk", "ensureOnline", 1), ("_ensureAiEgressAsk", "ensureAiEgress", 1)):
        assert len(re.findall(rf"\b{name}\b", strip_comments(function_body(core, user)))) == uses, (name, user)
        assert len(re.findall(rf"(?<!// )\b{name}\b(?=\()", code)) == uses + 1, f"{name} has a caller outside {user}"
        assert not re.search(rf"[=:,(]\s*{name}\b(?!\()", code), f"{name} is handed on under another name"


def test_the_consent_step_goes_online_from_two_places_only():
    ask = strip_comments(function_body((_STATIC / "app-core.js").read_text(encoding="utf-8"), "_ensureOnlineAsk"))
    assert ask.count("_postGoOnline(") == 2
    assert "if (opts.shownIn && _netDisclosureShown(opts.shownIn)) return _postGoOnline();" in ask
    assert "ok.onclick = async () => { if (_netDisclosureShown(host)) done(await _postGoOnline()); else disclose(); };" in ask
    assert ask.index("disclose();") < ask.index("ok.onclick = async"), "the popup draws the list before its button works"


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
    assert '{ shownIn: $("gw-disclosure"), still }' in core
