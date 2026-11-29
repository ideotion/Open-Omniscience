"""Row 510: an English reader gets the English plural form of every en.json value that has one.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

English ran with an empty map, so the "[one]...[other]..." values in en.json were never read and a count of 1
printed the plural key ("1 more space-time convergences ..."). i18n.js now keeps the en.json values that open with a
plural marker, and tf() alone reads them while English is the language. The gate runs over EVERY such value in
``en_plural_node_test.js``, which this file drives: no raw marker, the CLDR form for 0, 1, 2, 5, 21 and 1000, and
t() unchanged.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent


def test_every_english_plural_value_has_an_other_form():
    en = json.loads((_ROOT / "src" / "static" / "locales" / "en.json").read_text(encoding="utf-8"))
    plural = {k: v for k, v in en.items() if k != "_meta" and isinstance(v, str) and v.startswith("[")}
    assert plural, "no English plural value found"
    for key, value in plural.items():
        assert "[other]" in value, key
        assert "[few]" not in value and "[many]" not in value and "[two]" not in value, key


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_english_reader_gets_the_english_plural_form():
    out = subprocess.run(  # noqa: S603
        ["node", str(_ROOT / "tests" / "en_plural_node_test.js")],  # noqa: S607
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert out.returncode == 0, out.stdout + out.stderr
