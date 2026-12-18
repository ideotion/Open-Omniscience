"""Row 1038 (audit 0.7 D2-4, invariant #3): no top-bar control moves when the activity chip or the import pill appears.

R1076 (rows 1128/1129): above 600 px, and the activity host keeps a computed 160 px slot, empty or not; below 600 px the
hidden slots collapse, and the idle bar is two rows at phone widths.

Measured in a real Chromium, from the shipped index.html and app.css, at the widths the audit measured (and the phone
widths): the positions of every control right of the chip are read idle, then with the pill, the chip, both, a long
collecting label and the paused label, and must all be equal. Skipped (never a fabricated pass) where node or its
playwright package or a Chromium build is not reachable; CI pins the CSS through test_ui_invariants #3, and this file is
the measurement behind it.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import functools
import http.server
import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"

_NODE = r"""
const { chromium } = require("playwright");
(async () => {
  const base = process.argv[2];
  const b = await chromium.launch();
  const ids = ["health", "llm", "ui-simple-toggle", "tm-open", "rate-toggle", "net-toggle", "lang-switch"];
  const out = {};
  for (const w of [360, 375, 599, 600, 601, 800, 900, 1000, 1100, 1280, 1320, 1400, 1600]) {
    const p = await b.newPage({ viewport: { width: w, height: 800 } });
    await p.route(/\/api\//, (r) => r.fulfill({ status: 503, body: "{}", contentType: "application/json" }));
    await p.goto(base + "/static/index.html", { waitUntil: "load" });
    await p.waitForTimeout(500);
    const pos = () => p.evaluate((ids) => ids.map((id) => {
      const r = document.getElementById(id).getBoundingClientRect(); return Math.round(r.x) + "," + Math.round(r.y);
    }).join(" "), ids);
    const hostWidth = () => p.evaluate(() => document.getElementById("activity-host").getBoundingClientRect().width);
    const set = (imp, act, label, host) => p.evaluate(([imp, act, label, host]) => {
      document.getElementById("imp-pill").hidden = !imp;
      document.getElementById("activity").hidden = !act;
      document.getElementById("activity-label").textContent = label;
      document.getElementById("activity-host").textContent = act ? host : "";
    }, [imp, act, label, host]);
    await set(false, false, "Working…", "");
    const idle = await pos();
    const bar = await p.evaluate(() => Math.round(document.querySelector("header.topbar").getBoundingClientRect().height));
    const moved = [], hosts = [Math.round(await hostWidth())];
    for (const s of [[true, false, "Working…", ""], [false, true, "Working…", ""], [false, true, "Working…", "a.org"],
                     [true, true, "Collecting 12 345/67 890…", "a-rather-long-host-name.example.org"],
                     [true, true, "Collecting paused…", ""]]) {
      await set(...s);
      const q = await pos();
      hosts.push(Math.round(await hostWidth()));
      if (q !== idle) moved.push(JSON.stringify(s) + " -> " + q + " (idle " + idle + ")");
    }
    out[w] = { moved, hosts, bar };
    await p.close();
  }
  await b.close();
  console.log(JSON.stringify(out));
})().catch((e) => { console.error(String(e)); process.exit(3); });
"""


def _playwright_reachable() -> bool:
    if shutil.which("node") is None:
        return False
    probe = subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, timeout=60, check=False)
    return probe.returncode == 0


@pytest.mark.skipif(not _playwright_reachable(), reason="node or its playwright package is not reachable here")
def test_no_top_bar_control_moves_when_the_chip_or_the_pill_appears(tmp_path):
    handler = functools.partial(_Quiet, directory=str(_STATIC.parent))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        script = tmp_path / "topbar.js"
        script.write_text(_NODE, encoding="utf-8")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        proc = subprocess.run(["node", str(script), base], capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)
    finally:
        server.shutdown()
        server.server_close()
    if proc.returncode == 3 and "Executable doesn't exist" in proc.stderr:
        pytest.skip("no Chromium build for playwright here")
    assert proc.returncode == 0, proc.stderr
    seen = {int(w): v for w, v in json.loads(proc.stdout).items()}
    # Invariant #3 (R1076): above 600 px nothing right of the chip moves, and the host's computed width is 160 px whether it is
    # empty, short or long, the chip hidden or shown.
    moved = {w: v["moved"] for w, v in seen.items() if w >= 600 and v["moved"]}
    assert not moved, moved
    wrong = {w: v["hosts"] for w, v in seen.items() if w >= 600 and set(v["hosts"]) != {160}}
    assert not wrong, wrong
    # Below 600 px (R1076, row 1129) a hidden chip or pill takes no room: the idle phone bar is two rows (108 px), as before the
    # slots were reserved (row 1038 had made it three, 154 px, at 375 px).
    tall = {w: v["bar"] for w, v in seen.items() if w < 600 and v["bar"] > 108}
    assert not tall, tall
    # Above 600 px the idle bar is no taller than measured with R1076's slot: two rows up to 1240 px, one row from 1260 px (the
    # 1280 px laptop included). A ratchet: a taller bar here means the reserved slot grew.
    taller = {w: v["bar"] for w, v in seen.items() if w >= 600 and v["bar"] > (108 if w < 1260 else 62)}
    assert not taller, taller


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args) -> None:  # noqa: D401 - the test's output stays the assertion
        return
