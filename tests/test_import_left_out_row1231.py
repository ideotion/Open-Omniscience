"""Row 1231: a backup whose passphrase does not open it is left out of the run, and the import window names it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

The operator's ask (2026-12-21): importing a batch where some backups have the wrong passphrase must start the others,
leaving those out, instead of refusing the whole batch. The queue's own behaviour is pinned in
``tests/test_import_queue_keys.py``; this file pins what the window draws from ``left_out`` (driven in node, from the
shipped function), and that its two sentences ship in every locale.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.node_program import node_file

_ROOT = Path(__file__).resolve().parents[1]
_APP = _ROOT / "src" / "static" / "app-backup.js"
WRONG = (
    "Left out of this import because the passphrase is wrong: {names}. Nothing from these backups was imported, and "
    "the other backups did not wait for them. Import them again with the right passphrase."
)
UNCHECKED = (
    "Left out of this import: {name}. Its first volume does not open with the passphrase given, and its list of volumes "
    "could not be authenticated ({reason}), so a wrong passphrase cannot be told apart from a changed backup. Nothing "
    "from it was imported, and the other backups did not wait for it."
)

_NODE = r"""
const fs = require("fs");
const APP = fs.readFileSync(process.argv[1], "utf8");
const at = APP.indexOf("function _uxImLeftOutHtml(");
if (at < 0) { console.log(JSON.stringify({ error: "missing" })); process.exit(0); }
let depth = 0, end = -1;
for (let i = APP.indexOf("{", at); i < APP.length; i++) {
  if (APP[i] === "{") depth++;
  else if (APP[i] === "}" && --depth === 0) { end = i + 1; break; }
}
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
const t = (s) => "T[" + s + "]";
const tf = (s, v) => s.replace(/\{(\w+)\}/g, (m, k) => (v && v[k] != null ? String(v[k]) : m));
const fn = new Function("esc", APP.slice(at, end) + "; return _uxImLeftOutHtml;")(esc);
const out = {
  none: fn({}, t, tf) + "|" + fn({ left_out: [] }, t, tf),
  both: fn({ left_out: [
    { label: "a<b>", why: "wrong", reason: null },
    { label: "c", why: "wrong", reason: null },
    { label: "d", why: "unchecked", reason: "this backup has no signature" },
  ] }, t, tf),
  with: fn({ left_out: [
    { label: "c", why: "wrong", reason: null, with: ["large_data"] },
    { label: "d<i>", why: "unchecked", reason: "this backup has no signature", with: ["large_data", "hf_models"] },
    { label: "e", why: "wrong", reason: null, with: ["something else"] },
  ] }, t, tf),
};
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def drawn() -> dict:
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    proc = subprocess.run(["node", node_file(_NODE), str(_APP)], capture_output=True, text=True, timeout=60, check=True)
    got = json.loads(proc.stdout)
    assert "error" not in got, got
    return got


def test_nothing_is_drawn_when_nothing_was_left_out(drawn):
    assert drawn["none"] == "|"


def test_left_out_backups_are_named_visibly_with_the_reason_and_isolated(drawn):
    html = drawn["both"]
    lines = html.split('<div class="card-caveat">')[1:]
    assert len(lines) == 2  # one line for the wrong ones together, one per unchecked backup; visible, never behind a toggle
    iso = '<bdi translate="no">{}</bdi>'
    assert lines[0] == WRONG.format(names=iso.format("a&lt;b&gt;") + ", " + iso.format("c")) + "</div>"
    assert lines[1] == UNCHECKED.format(name=iso.format("d"), reason="T[this backup has no signature]") + "</div>"
    assert "<b>" not in html  # a folder name is text, never markup


LARGE = "Left out with {name}: the large data in its folder."
MODELS = "Left out with {name}: the Hugging Face models it carries."


def test_what_a_left_out_backup_took_with_it_is_named_with_it(drawn):
    """Row 1250 (R1114): the large data of its folder and the models it carries are named with the backup."""
    lines = drawn["with"].split('<div class="card-caveat">')[1:]
    iso = '<bdi translate="no">{}</bdi>'
    tail = [ln.removesuffix("</div>") for ln in lines[2:]]
    assert tail == [LARGE.format(name=iso.format("c")), LARGE.format(name=iso.format("d&lt;i&gt;")),
                    MODELS.format(name=iso.format("d&lt;i&gt;"))]
    assert "something else" not in drawn["with"]
    assert "Left out with" not in drawn["both"]  # nothing taken with it, nothing said


def test_both_sentences_ship_in_every_locale_and_keep_their_placeholders():
    for path in sorted((_ROOT / "src" / "static" / "locales").glob("*.json")):
        table = json.loads(path.read_text(encoding="utf-8"))
        for key, slots in ((WRONG, ("{names}",)), (UNCHECKED, ("{name}", "{reason}")), (LARGE, ("{name}",)), (MODELS, ("{name}",))):
            assert key in table, (path.name, key[:40])
            for slot in slots:
                assert table[key].count(slot) == 1, (path.name, slot)
        for key in ("Import finished, some backups left out", "Left out", LARGE, MODELS):
            assert table.get(key), (path.name, key)
    app = _APP.read_text(encoding="utf-8")
    assert WRONG in app and UNCHECKED in app
