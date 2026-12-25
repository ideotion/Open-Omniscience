"""Row 1027 (R1021): the search tabs are kept in the browser's storage only while search history is on.

The tabs hold the reader's queries, filters and up to 5,000 article ids each. With history off (the default) they live in the
page's memory only, and a copy an earlier version stored is removed at the first load that finds history off. Clearing the
history closes and removes them; the panic wipe removes them with the other personal entries the page kept.
The storage functions are lifted out of app-analysis.js and driven under node against a fake localStorage.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from tests.js_source_helper import function_body, function_source, read_static
from tests.node_program import node_file

_ANALYSIS = read_static("app-analysis.js")
_KEY = "oo.an.tabs.v1"


def _run(hist: object, start: dict, then: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    prog = "\n".join([
        "const store = " + json.dumps(start) + ";",
        "const localStorage = {getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); },",
        "  removeItem: (k) => { delete store[k]; }};",
        f'const _AN_TABS_KEY = "{_KEY}";',
        "let _advHist = " + json.dumps(hist) + ";",
        "let _anStoreSuppressed = false;",
        'let _anTabs = [{id: "t1", key: "q:x", label: "x", kind: "query", query: "secret words"}];',
        'let _anActiveId = "t1";',
        function_source(_ANALYSIS, "_anForgetStoredTabs"),
        function_source(_ANALYSIS, "_anTabsFollowHistory"),
        function_source(_ANALYSIS, "_anSaveTabs"),
        then,
        "process.stdout.write(JSON.stringify(store));",
    ])
    out = subprocess.run([node, node_file(prog)], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


_OLD = {_KEY: json.dumps({"tabs": [{"id": "old", "query": "earlier search"}], "active": "old"}), "oo.theme": "ink"}


def test_with_history_off_a_save_writes_nothing_and_removes_the_stored_copy():
    store = _run({"enabled": False}, _OLD, "_anSaveTabs();")
    assert _KEY not in store and store["oo.theme"] == "ink"


def test_with_history_not_known_yet_nothing_is_written_and_nothing_removed():
    assert _run(None, {}, "_anSaveTabs();") == {}
    assert _run(None, _OLD, "_anSaveTabs(); _anTabsFollowHistory();") == _OLD


def test_with_history_on_the_open_tabs_are_stored():
    store = _run({"enabled": True}, {}, "_anSaveTabs();")
    assert json.loads(store[_KEY])["tabs"][0]["query"] == "secret words"


def test_the_first_load_that_finds_history_off_removes_what_an_earlier_version_stored():
    assert _KEY not in _run({"enabled": False}, _OLD, "_anTabsFollowHistory();")
    assert "secret words" in _run({"enabled": True}, _OLD, "_anTabsFollowHistory();")[_KEY]


def test_history_load_and_clear_and_boot_are_wired():
    assert "_anTabsFollowHistory()" in function_body(_ANALYSIS, "_advHistLoad")
    clear = function_body(_ANALYSIS, "_advHistClear")
    assert "close the open search tabs" in clear
    assert clear.index("_anForgetStoredTabs()") < clear.index("await _advHistLoad()")
    assert "_anTabs = []" in clear
    boot = read_static("app-boot.js")
    assert "_advApplyFirstRunHistoryChoice()).catch(() => {}).finally(() => {" in boot
    assert "setTimeout(() => { try { _advHistLoad(); }" in boot  # one more try when the first is not answered
    assert 'window.addEventListener("storage"' in _ANALYSIS


def test_the_panic_wipe_removes_the_tabs_and_says_what_it_cannot_reach():
    backup = read_static("app-backup.js")
    wipe = function_body(backup, "panicWipe")
    store = function_body(backup, "_wipePageStorage")
    for k in ('"oo.an.tabs.v1"', '"oo.an.prov."', '"oo.ui.simple.state"'):
        assert k in store, k
    assert wipe.index("_wipePageStorage()") < wipe.index('"/api/safety/panic"')  # removed even if the server wipe fails
    assert "_wipePageStorage()" in function_body(backup, "uninstallApp")
    assert "keys and caches" not in wipe
    assert "Your browser's own history and cache are outside the app's reach" in wipe
    assert "Your browser's own history and cache are outside the app's reach" in function_body(backup, "uninstallApp")
    html = read_static("index.html")
    assert "keys and caches on this machine" not in html
    assert "Your browser's own history and cache are outside the app's reach" in html


def test_after_another_window_removed_the_tabs_this_window_does_not_write_them_back_until_its_reader_acts():
    # the second security read: a removal elsewhere (history clear, panic wipe) re-reads the setting, forget-only
    assert _KEY not in _run({"enabled": True}, {}, "_anStoreSuppressed = true; _anTabsFollowHistory();")
    assert _KEY in _run({"enabled": True}, {}, "_anStoreSuppressed = true; _anTabsFollowHistory(); _anSaveTabs();")
    listener = _ANALYSIS.split('window.addEventListener("storage"', 1)[1].split("});", 1)[0]
    assert listener.index("_anStoreSuppressed = true") < listener.index("_advHistLoad()")


def test_the_panic_wipe_clears_the_page_storage_again_after_the_server_answers():
    wipe = function_body(read_static("app-backup.js"), "panicWipe")
    after = wipe.split('api("/api/safety/panic"', 1)[1]
    assert after.index("_wipePageStorage()") < after.index("encrypted_corpus")
