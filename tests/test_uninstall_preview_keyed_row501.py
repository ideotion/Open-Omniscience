"""Row 501: the uninstall preview on Settings is keyed sentence by sentence in every language, never English fragments welded
into a list, and every folder it names rides as a value isolated left-to-right (R835)."""
from __future__ import annotations

import json
from pathlib import Path

from tests.js_source_helper import function_source, read_static

ROOT = Path(__file__).resolve().parents[1]
KEYS = ["Will remove the virtualenv.", "No virtualenv found.", "Will remove {n} desktop launcher.",
        "Will remove {n} desktop launchers.", "No desktop launchers found.", "Will delete the app folder {path}.",
        "Will overwrite and delete your data and keys at {path}.", "Your data at {path} is kept."]


def _preview_body() -> str:
    # The fetch and the drawing: the preview is drawn through ooLiveHtml from _uninstallPreviewHtml, so a
    # language switch redraws it (row 352's frozen-renderer scan).
    js = read_static("app-backup.js")
    fetch = function_source(js, "onUninstallMode")
    assert "ooLiveHtml(box, () => _uninstallPreviewHtml(p))" in fetch
    return function_source(js, "_uninstallPreviewHtml")


def test_the_preview_is_keyed_and_the_old_fragments_are_gone():
    body = _preview_body()
    for k in KEYS:
        assert f'"{k}"' in body, k
    assert "Will remove: " not in body and "(none found)" not in body and "launcher(s)" not in body
    assert '<bdi translate="no" dir="ltr">' in body  # the folder is isolated for right-to-left lines


def test_every_preview_sentence_is_translated_with_its_placeholder():
    for p in sorted((ROOT / "src" / "static" / "locales").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        for k in KEYS:
            assert d.get(k), (p.name, k)
            for ph in ("{n}", "{path}"):
                assert (ph in k) == (ph in d[k]), (p.name, k)
