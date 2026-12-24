"""Row 1390: the encryption panel says what the passphrase does NOT cover, and no longer that every store is encrypted."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from src.api import unlock

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "static"


def test_the_panel_says_what_is_outside_for_every_encrypted_library():
    out = subprocess.run(
        ["node", str(ROOT / "tests" / "at_rest_words_row1390_node_test.js")], capture_output=True, text=True, timeout=60, check=False
    )
    assert out.returncode == 0, out.stdout + out.stderr


def test_the_overstating_words_are_gone_and_the_file_names_survive_every_translation():
    """A person looks for these names on the disk, so no translation may change one."""
    for loc in sorted((STATIC / "locales").glob("*.json")):
        words = json.loads(loc.read_text(encoding="utf-8"))
        assert "Every store is encrypted." not in words and "every store is already encrypted" not in words, loc.name
        assert words[unlock.NOTHING_LEFT], loc.name
        copies = next(v for k, v in words.items() if k.startswith("The app does not look for every older copy."))
        for name in ("pre-encrypt-….db", "pre-restore-….db", "open_omniscience.db", "anchors.db", "keys"):
            assert name in copies, f"{loc.name}: {name}"
