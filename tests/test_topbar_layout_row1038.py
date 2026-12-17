"""Row 1038 (audit 0.7 D2-4, invariant #3): no top-bar control moves when the activity chip or the import pill appears.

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
  for (const w of [375, 600, 800, 900, 1000, 1100, 1280, 1320, 1400, 1600]) {
    const p = await b.newPage({ viewport: { width: w, height: 800 } });
    await p.route(/\/api\//, (r) => r.fulfill({ status: 503, body: "{}", contentType: "application/json" }));
    await p.goto(base + "/static/index.html", { waitUntil: "load" });
    await p.waitForTimeout(500);
    const pos = () => p.evaluate((ids) => ids.map((id) => {
      const r = document.getElementById(id).getBoundingClientRect(); return Math.round(r.x) + "," + Math.round(r.y);
    }).join(" "), ids);
    const set = (imp, act, label) => p.evaluate(([imp, act, label]) => {
      document.getElementById("imp-pill").hidden = !imp;
      document.getElementById("activity").hidden = !act;
      document.getElementById("activity-label").textContent = label;
      document.getElementById("activity-host").textContent = act ? "a-rather-long-host-name.example.org" : "";
    }, [imp, act, label]);
    await set(false, false, "Working…");
    const idle = await pos();
    const moved = [];
    for (const s of [[true, false, "Working…"], [false, true, "Working…"], [true, true, "Collecting 12 345/67 890…"],
                     [true, true, "Collecting paused…"]]) {
      await set(...s);
      const q = await pos();
      if (q !== idle) moved.push(JSON.stringify(s) + " -> " + q + " (idle " + idle + ")");
    }
    out[w] = moved;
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
    moved = {w: m for w, m in json.loads(proc.stdout).items() if m}
    assert not moved, moved


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args) -> None:  # noqa: D401 - the test's output stays the assertion
        return
