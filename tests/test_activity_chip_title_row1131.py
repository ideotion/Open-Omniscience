"""Row 1131 (regression audit G-11): the activity chip's hover carries its words.

At narrow widths the chip is its spinner only, and above them its label can be cut, so "paused" could not be read without
opening the task manager. ``_paintActivity`` now writes the label and host into the chip's title (shown by the #oo-tip
bubble on hover, focus or long press), in the page's language: the chip is marked ``data-i18n-dyn`` so the DOM translator does
not put the first English title back, and the one oo:langchange listener repaints it.
"""

from __future__ import annotations

from pathlib import Path

from tests.js_source_helper import function_source

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "static"


def test_the_chip_title_carries_its_label_and_host():
    body = function_source((STATIC / "app-core.js").read_text(encoding="utf-8"), "_paintActivity")
    assert '[$("activity-label").textContent, host.textContent].filter(Boolean).join(" ")' in body
    assert 'el.title = (said ? said + " · " : "") + T("Activity & vitals — click to open the task manager");' in body
    # "Working…" is written through t() now that the chip translates itself.
    assert 'textContent = T("Working…")' in body and 'textContent = "Working…"' not in body
    # Every label write goes through T/TF (the chip is data-i18n-dyn, so the DOM translator no longer reaches it): the bare
    # background label ("Collecting…") included.
    assert ": T(_bg);" in body and ": _bg;" not in body
    assert 'el.setAttribute("aria-label", T("Activity & vitals — click to open the task manager"));' in body


def test_the_chip_owns_its_title():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert '<span id="activity" class="activity" hidden data-i18n-dyn role="status"' in html
    boot = (STATIC / "app-boot.js").read_text(encoding="utf-8")
    assert 'if (typeof _paintActivity === "function") _paintActivity();' in boot  # repainted on a language switch
